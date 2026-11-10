param(
    [string]$BirdResultDirectory = "packages/tableflow-bench/extraction/results/bird_zcloud_deepseek_v4_flash_fair_r1_20260914",
    [string]$SpiderResultDirectory = "packages/tableflow-bench/extraction/results/spider2_dbt_deepseek_r1_20260919",
    [string]$RunLabel = "spider2_dbt_deepseek_r1_20260919",
    [ValidateRange(1, 3)]
    [int]$BirdRecoveryPasses = 2,
    [ValidateRange(60, 900)]
    [int]$BirdTaskTimeoutSeconds = 180,
    [ValidateRange(180, 1800)]
    [int]$SpiderTaskTimeoutSeconds = 600,
    [ValidateRange(1, 10)]
    [int]$SpiderSmokeTasks = 3,
    [ValidateRange(1, 30)]
    [int]$SpiderBatchSize = 15,
    [ValidateRange(2, 6)]
    [int]$SpiderWorkerCount = 4,
    # A completed recovery may still leave bounded, documented provider
    # timeouts. They are not model-quality failures and should not prevent an
    # independent Spider run from beginning.
    [switch]$ProceedWithResidualBirdInfra,
    [switch]$SkipBirdRecovery
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"
$birdRoot = if ([IO.Path]::IsPathRooted($BirdResultDirectory)) { $BirdResultDirectory } else { Join-Path $projectRoot $BirdResultDirectory }
$spiderRoot = if ([IO.Path]::IsPathRooted($SpiderResultDirectory)) { $SpiderResultDirectory } else { Join-Path $projectRoot $SpiderResultDirectory }
$statePath = Join-Path $spiderRoot "queue_state.json"
New-Item -ItemType Directory -Force -Path $spiderRoot | Out-Null

function Save-State([string]$Phase, [string]$Status, [hashtable]$Extra = @{}) {
    $state = [ordered]@{
        run_label = $RunLabel
        phase = $Phase
        status = $Status
        updated_at_utc = (Get-Date).ToUniversalTime().ToString("o")
        bird_result_directory = $birdRoot
        spider_result_directory = $spiderRoot
    }
    foreach ($key in $Extra.Keys) { $state[$key] = $Extra[$key] }
    $state | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $statePath -Encoding utf8
}

function Set-ProcessEnvironmentFromUser([string]$Name) {
    $value = [Environment]::GetEnvironmentVariable($Name, "User")
    if ($value) { Set-Item -Path "Env:$Name" -Value $value }
}

function Get-BirdPendingByBackend {
    $blocking = @("infra_failure", "cleanup_failure", "usage_unavailable", "quota_exhausted")
    $manifestPath = Join-Path $projectRoot "packages/tableflow-bench/extraction/manifests/bird_interact_lite_exp_a300_seed20260823.json"
    $ids = @((Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json).task_ids)
    $result = @{}
    foreach ($backend in @("our", "claude-code", "codex")) {
        $path = Join-Path $birdRoot "a-interact/deepseek-v4-flash/replicate-01/$backend.jsonl"
        $valid = [System.Collections.Generic.HashSet[string]]::new()
        if (Test-Path -LiteralPath $path) {
            foreach ($line in [IO.File]::ReadLines($path, [Text.UTF8Encoding]::new($false))) {
                if ([string]::IsNullOrWhiteSpace($line)) { continue }
                $row = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json
                if ($row.task_id -and $blocking -notcontains [string]$row.error_class) { [void]$valid.Add([string]$row.task_id) }
            }
        }
        $result[$backend] = @($ids | Where-Object { -not $valid.Contains($_) })
    }
    return $result
}

# Phase 1: retain the canonical BIRD stream, but ask its resumable runner to
# retry only records with no valid history. This never overwrites an earlier
# scored result and no model call is made for the other 847 completed rows.
$remaining = @{}
$remainingCount = 0
if (-not $SkipBirdRecovery) {
    foreach ($name in @("BIRD_API_BASE", "BIRD_API_KEY")) { Set-ProcessEnvironmentFromUser $name }
    if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY) { throw "Saved BIRD gateway configuration is missing." }
    $birdRunner = Join-Path $PSScriptRoot "run_bird_deepseek_fair_formal.ps1"
    for ($pass = 1; $pass -le $BirdRecoveryPasses; $pass++) {
        $pending = Get-BirdPendingByBackend
        $pendingCount = @($pending.Values | ForEach-Object { $_.Count } | Measure-Object -Sum).Sum
        Save-State "bird_recovery" "running" @{ pass = $pass; pending_by_backend = $pending; pending_total = $pendingCount }
        if ($pendingCount -eq 0) { break }
        Write-Host "BIRD recovery pass $pass/${BirdRecoveryPasses}: $pendingCount records without a valid result."
        foreach ($backend in @("our", "claude-code", "codex")) {
            if ($pending[$backend].Count -eq 0) { continue }
            # The fair runner scans the locked manifest but SkipIfAnyValidRecord
            # makes this a no-call skip for every completed task.
            & $birdRunner -StartAt 1 -EndAt 300 -BatchSize 15 -Backends @($backend) `
                -TaskTimeoutSeconds $BirdTaskTimeoutSeconds -SkipPreflight -SkipIfAnyValidRecord `
                -ResultDirectory $birdRoot -RunLabel "bird_deepseek_recovery_$pass"
            if ($LASTEXITCODE -ne 0) { throw "BIRD recovery runner failed for $backend on pass $pass." }
        }
    }
    $remaining = Get-BirdPendingByBackend
    $remainingCount = @($remaining.Values | ForEach-Object { $_.Count } | Measure-Object -Sum).Sum
}
if ($remainingCount -gt 0) {
    Save-State "bird_recovery" $(if ($ProceedWithResidualBirdInfra) { "residual_infra" } else { "blocked" }) `
        @{ pending_by_backend = $remaining; pending_total = $remainingCount }
    if (-not $ProceedWithResidualBirdInfra) {
        throw "BIRD recovery stopped with $remainingCount records still lacking a valid result. Spider will not start until they are resolved."
    }
    Write-Warning "Proceeding to Spider with $remainingCount documented BIRD infrastructure-only records."
}

# Phase 2: freeze the actually runnable public local subset. The official
# release lists 68 DBT tasks, but this machine has 67 local DuckDB sources;
# gitcoin001 is recorded as omitted rather than treated as a model failure.
foreach ($name in @("SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")) { Set-ProcessEnvironmentFromUser $name }
foreach ($name in @("SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")) {
    if (-not (Get-Item "Env:$name" -ErrorAction SilentlyContinue)) { throw "Saved $name is missing." }
}
$preflight = Join-Path $spiderRoot "preflight.json"
& python -m extraction.spider2_dbt.cli --root $env:SPIDER2_DBT_ROOT --dbt-executable $env:SPIDER2_DBT_EXECUTABLE --output $preflight
if ($LASTEXITCODE -ne 0) { throw "Spider2-DBT preflight command failed." }
$preflightData = Get-Content -LiteralPath $preflight -Raw | ConvertFrom-Json
$taskIds = @($preflightData.local_task_ids)
if ($taskIds.Count -ne 67) { throw "Expected 67 locally runnable Spider2-DBT tasks, found $($taskIds.Count)." }
@{ task_ids = $taskIds; omitted_public_tasks = @("gitcoin001"); source_task_count = 68 } |
    ConvertTo-Json -Depth 3 | Set-Content -LiteralPath (Join-Path $spiderRoot "local_task_manifest.json") -Encoding utf8

Save-State "spider_bridges" "starting" @{ local_task_count = $taskIds.Count; omitted_public_tasks = @("gitcoin001") }
& (Join-Path $PSScriptRoot "start_spider2_dbt_protocol_bridges.ps1") -ReplaceExisting
if ($LASTEXITCODE -ne 0) { throw "Could not start Spider2-DBT protocol bridges." }
$env:SPIDER2_DBT_CLAUDE_API_BASE = "http://127.0.0.1:4033/v1"
$env:SPIDER2_DBT_CODEX_API_BASE = "http://127.0.0.1:4034/v1"

$spiderRunner = Join-Path $PSScriptRoot "run_spider2_dbt_resumable.ps1"
$spiderParallelRunner = Join-Path $PSScriptRoot "run_spider2_dbt_parallel_resumable.ps1"
$smokeRoot = Join-Path $spiderRoot "smoke_deadline_v3"
$smokeEnd = [Math]::Min($SpiderSmokeTasks, $taskIds.Count)
Save-State "spider_smoke" "running" @{ task_count = $smokeEnd; result_directory = $smokeRoot }
& $spiderRunner -StartAt 1 -EndAt $smokeEnd -Replicates @(1) -Models @("deepseek-v4-flash") `
    -Backends @("our", "claude-code", "codex") -OurAgentMode project_actions -OurMaxTurns 48 -MaxTurns 48 `
    -MaxInfraRetries 1 -RequestTimeoutSeconds 180 -TransportRetries 1 -HeadlessTimeoutSeconds $SpiderTaskTimeoutSeconds `
    -ConsecutiveInfraFailureLimit 2 -ResultDirectory $smokeRoot -RunLabel "$RunLabel`_smoke_rolefix_v2"
if ($LASTEXITCODE -ne 0) { throw "Spider2-DBT smoke runner failed." }

foreach ($backend in @("our", "claude-code", "codex")) {
    $path = Join-Path $smokeRoot "deepseek-v4-flash/replicate-01/$backend.jsonl"
    $infra = @()
    if (Test-Path -LiteralPath $path) {
        $infra = @([IO.File]::ReadLines($path, [Text.UTF8Encoding]::new($false)) | ForEach-Object { $_.TrimStart([char]0xFEFF) | ConvertFrom-Json } | Where-Object { $_.error_class -eq "infra_failure" })
    }
    if ($infra.Count -gt 0) { throw "Spider2-DBT smoke has infrastructure failures for $backend; formal run is blocked." }
}

# Phase 3: workers own disjoint task sets and result streams, then merge only
# after their batch exits. This permits parallel DBT work without JSONL or
# submission-file races; each worker remains internally serial and bounded.
for ($start = 1; $start -le $taskIds.Count; $start += $SpiderBatchSize) {
    $end = [Math]::Min($start + $SpiderBatchSize - 1, $taskIds.Count)
    Save-State "spider_formal" "running" @{ batch_start = $start; batch_end = $end; local_task_count = $taskIds.Count; worker_count = $SpiderWorkerCount }
    & $spiderParallelRunner -StartAt $start -EndAt $end -WorkerCount $SpiderWorkerCount -Models @("deepseek-v4-flash") `
        -Backends @("our", "claude-code", "codex") -OurMaxTurns 48 -MaxTurns 48 -MaxInfraRetries 1 `
        -RequestTimeoutSeconds 180 -TransportRetries 1 -TaskTimeoutSeconds $SpiderTaskTimeoutSeconds `
        -ResultDirectory $spiderRoot -RunLabel $RunLabel
    if ($LASTEXITCODE -ne 0) { throw "Spider2-DBT formal batch $start-$end failed; saved records can be resumed." }
}
Save-State "complete" "complete" @{ local_task_count = $taskIds.Count; omitted_public_tasks = @("gitcoin001") }
Write-Host "DeepSeek BIRD recovery and Spider2-DBT formal replicate 1 completed. Results: $spiderRoot"
