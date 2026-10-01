param(
    [ValidateRange(2, 16)]
    [int]$SpiderWorkerCount = 12,
    [ValidateRange(1, 8)]
    [int]$BirdWorkerCount = 4,
    [ValidateRange(1, 4)]
    [int]$MaxStageAttempts = 2,
    [string]$QueueDirectory = "packages/tableflow-bench/extraction/results/gpt_completion_r2_r3_20260929"
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultsRoot = Join-Path $projectRoot "packages/tableflow-bench/extraction/results"
$queueRoot = if ([IO.Path]::IsPathRooted($QueueDirectory)) { $QueueDirectory } else { Join-Path $projectRoot $QueueDirectory }
$statePath = Join-Path $queueRoot "completion_state.json"
New-Item -ItemType Directory -Force -Path $queueRoot | Out-Null

$model = "gpt-5.6-terra"
$spiderRuns = @(
    @{ stage = "spider-r2"; directory = "spider2_dbt_gpt_terra_formal_r2_harness20_20260929" },
    @{ stage = "spider-r3"; directory = "spider2_dbt_gpt_terra_formal_r3_harness20_20260929" }
)
$birdRuns = @(
    @{ stage = "bird-r2"; directory = "bird_zcloud_gpt_terra_fair_r2_20260929" },
    @{ stage = "bird-r3"; directory = "bird_zcloud_gpt_terra_fair_r3_20260929" }
)

function Import-UserEnvironment([string[]]$Names) {
    foreach ($name in $Names) {
        $saved = [Environment]::GetEnvironmentVariable($name, "User")
        if ([string]::IsNullOrWhiteSpace($saved)) { throw "Missing persisted environment variable: $name" }
        Set-Item -Path "Env:$name" -Value $saved
    }
}

function Save-State([string]$Stage, [string]$Status, [string]$Detail) {
    [ordered]@{
        updated_at = (Get-Date).ToString("o")
        model = $model
        stage = $Stage
        status = $Status
        detail = $Detail
        spider_worker_count = $SpiderWorkerCount
        bird_worker_count = $BirdWorkerCount
        spider_step_limit = 20
        spider_process_watchdog_seconds = 1800
        completed_stages = @($script:completedStages)
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $statePath -Encoding utf8
}

function Get-CanonicalCounts([string]$Directory, [int]$ExpectedTasks) {
    $counts = @{}
    foreach ($backend in "our", "claude-code", "codex") {
        $stream = Join-Path $Directory "$model/replicate-01/$backend.jsonl"
        $latest = @{}
        if (Test-Path -LiteralPath $stream) {
            foreach ($line in [IO.File]::ReadLines($stream, [Text.UTF8Encoding]::new($false))) {
                try {
                    $row = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json
                    if ($row.task_id) { $latest[[string]$row.task_id] = $row }
                }
                catch { }
            }
        }
        $rows = @($latest.Values)
        $counts[$backend] = [pscustomobject]@{
            valid = @($rows | Where-Object { $_.error_class -ne "infra_failure" }).Count
            infra = @($rows | Where-Object { $_.error_class -eq "infra_failure" }).Count
            expected = $ExpectedTasks
        }
    }
    return $counts
}

function Test-StageComplete([hashtable]$Counts, [int]$ExpectedTasks) {
    return @($Counts.Values | Where-Object { $_.valid -lt $ExpectedTasks }).Count -eq 0
}

function Test-GatewayStop([string]$Message) {
    return $Message -match "(?i)invalid token|quota|insufficient|balance|credit|authentication"
}

function Invoke-SpiderStage([hashtable]$Run) {
    $resultDirectory = Join-Path $resultsRoot $Run.directory
    # GPT's proven Spider r1 route uses the local OpenAI-compatible forwarder.
    # It preserves the upstream wire protocol while avoiding the gateway's
    # unsupported JSON-object mode for the bounded project-action bridge.
    $forwarder = Join-Path $PSScriptRoot "start_spider2_dbt_openai_forwarder.ps1"
    $forwarderLedger = Join-Path $resultDirectory "usage-ledger/our-forwarder.jsonl"
    & $forwarder -Models @($model) -ReplaceExisting -UsageLedgerPath $forwarderLedger
    $env:SPIDER2_DBT_OUR_API_BASE = "http://127.0.0.1:4035/v1"
    for ($attempt = 1; $attempt -le $MaxStageAttempts; $attempt++) {
        $before = Get-CanonicalCounts -Directory $resultDirectory -ExpectedTasks 67
        if (Test-StageComplete -Counts $before -ExpectedTasks 67) { return }
        Save-State -Stage $Run.stage -Status "running" -Detail "attempt $attempt/$MaxStageAttempts; $SpiderWorkerCount isolated workers; 20 model-request limit"
        try {
            # GPT's observed r1 P90 was several minutes end-to-end. Keep the
            # 20-step and 1800s task ceilings, but do not misclassify one slow
            # upstream completion as an infrastructure failure.
            & (Join-Path $PSScriptRoot "run_spider2_dbt_parallel_resumable.ps1") `
                -WorkerCount $SpiderWorkerCount `
                -MaxActiveAgentTasks $SpiderWorkerCount `
                -Models @($model) `
                -Backends @("our", "claude-code", "codex") `
                -MaxTurns 20 `
                -OurMaxTurns 20 `
                -OurMaxOutputTokens 1600 `
                -OurDisableProviderJsonMode `
                -MaxInfraRetries 3 `
                -StopOnProviderCapacityFailure `
                -ConsecutiveInfraFailureLimit 3 `
                -RequestTimeoutSeconds 600 `
                -TransportRetries 0 `
                -TaskTimeoutSeconds 1800 `
                -ResultDirectory $resultDirectory `
                -RunLabel $Run.directory
        }
        catch {
            if (Test-GatewayStop $_.Exception.Message) {
                Save-State -Stage $Run.stage -Status "paused_gateway" -Detail $_.Exception.Message
                throw
            }
            Save-State -Stage $Run.stage -Status "recovering" -Detail $_.Exception.Message
        }
        $after = Get-CanonicalCounts -Directory $resultDirectory -ExpectedTasks 67
        if (Test-StageComplete -Counts $after -ExpectedTasks 67) { return }
        Start-Sleep -Seconds (20 * $attempt)
    }
    $final = Get-CanonicalCounts -Directory $resultDirectory -ExpectedTasks 67
    Save-State -Stage $Run.stage -Status "needs_gateway_recovery" -Detail "Stage remains incomplete after bounded retries; do not advance to the next stage."
    throw "Spider stage $($Run.stage) remains incomplete after bounded recovery."
}

function Invoke-BirdStage([hashtable]$Run) {
    $resultDirectory = Join-Path $resultsRoot $Run.directory
    for ($attempt = 1; $attempt -le $MaxStageAttempts; $attempt++) {
        $before = Get-CanonicalCounts -Directory $resultDirectory -ExpectedTasks 300
        if (Test-StageComplete -Counts $before -ExpectedTasks 300) { return }
        Save-State -Stage $Run.stage -Status "running" -Detail "attempt $attempt/$MaxStageAttempts; $BirdWorkerCount isolated official BIRD stacks"
        try {
            & (Join-Path $PSScriptRoot "run_bird_deepseek_parallel_resumable.ps1") `
                -WorkerCount $BirdWorkerCount `
                -BatchSize 15 `
                -TaskTimeoutSeconds 180 `
                -NativeMcpTimeoutSeconds 150 `
                -CliAgentMode action-json `
                -Model $model `
                -ServiceModel "openai/gpt-5.6-terra" `
                -OurStructuredOutputMode json_object `
                -ResultDirectory $resultDirectory `
                -RunLabel $Run.directory `
                -SkipIfAnyValidRecord
        }
        catch {
            if (Test-GatewayStop $_.Exception.Message) {
                Save-State -Stage $Run.stage -Status "paused_gateway" -Detail $_.Exception.Message
                throw
            }
            Save-State -Stage $Run.stage -Status "recovering" -Detail $_.Exception.Message
        }
        $after = Get-CanonicalCounts -Directory $resultDirectory -ExpectedTasks 300
        if (Test-StageComplete -Counts $after -ExpectedTasks 300) { return }
        Start-Sleep -Seconds (30 * $attempt)
    }
    $final = Get-CanonicalCounts -Directory $resultDirectory -ExpectedTasks 300
    Save-State -Stage $Run.stage -Status "needs_gateway_recovery" -Detail "Stage remains incomplete after bounded retries; do not advance to the next stage."
    throw "BIRD stage $($Run.stage) remains incomplete after bounded recovery."
}

Import-UserEnvironment -Names @("BIRD_API_BASE", "BIRD_API_KEY", "SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")
$script:completedStages = [System.Collections.Generic.List[string]]::new()

try {
    foreach ($run in $spiderRuns) {
        Invoke-SpiderStage -Run $run
        [void]$completedStages.Add($run.stage)
        Save-State -Stage $run.stage -Status "completed" -Detail "Spider stage completed or retained only audited terminal infrastructure records."
    }
    foreach ($run in $birdRuns) {
        Invoke-BirdStage -Run $run
        [void]$completedStages.Add($run.stage)
        Save-State -Stage $run.stage -Status "completed" -Detail "BIRD stage completed or retained only audited terminal infrastructure records."
    }
    Save-State -Stage "complete" -Status "complete" -Detail "All GPT r2/r3 stages have completed."
}
catch {
    if (-not (Test-GatewayStop $_.Exception.Message)) {
        Save-State -Stage "failed" -Status "failed" -Detail $_.Exception.Message
    }
    throw
}
