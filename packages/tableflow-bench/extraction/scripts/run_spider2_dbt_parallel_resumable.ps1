param(
    [int]$StartAt = 1,
    [int]$EndAt = 0,
    # DBT materializes a separate temporary workspace per task. The runner
    # supports up to 16 isolated workers on the evaluation machine; callers
    # should tune this to the gateway and local CLI capacity.
    [ValidateRange(2, 16)]
    [int]$WorkerCount = 4,
    # Keep workers isolated while limiting simultaneous full agent tasks when
    # the shared model route has lower admission capacity than the local PC.
    [ValidateRange(0, 16)]
    [int]$MaxActiveAgentTasks = 0,
    [string[]]$Models = @("deepseek-v4-flash"),
    [string[]]$Backends = @("our", "claude-code", "codex"),
    # Optional sparse task selection for protocol recoveries. When supplied,
    # tasks are still partitioned and isolated exactly like a normal range.
    [string[]]$TaskIds = @(),
    [int]$MaxTurns = 20,
    [int]$OurMaxTurns = 20,
    [ValidateRange(0, 100000)]
    [int]$OurMaxOutputTokens = 2400,
    [switch]$OurDisableProviderJsonMode,
    [int]$MaxInfraRetries = 1,
    [switch]$RetryHeadlessTimeouts,
    [switch]$StopOnProviderCapacityFailure,
    [ValidateRange(0, 100)]
    [int]$ConsecutiveInfraFailureLimit = 3,
    [double]$RequestTimeoutSeconds = 180,
    [int]$TransportRetries = 1,
    # This is a hung-process watchdog, not a model-quality deadline. The
    # bridge-enforced MaxTurns budget is the shared stopping rule.
    [ValidateRange(600, 7200)]
    [int]$TaskTimeoutSeconds = 1800,
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/spider2_dbt_large_scale",
    [string]$RunLabel = "spider2_dbt_large_scale"
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultRoot = if ([IO.Path]::IsPathRooted($ResultDirectory)) { $ResultDirectory } else { Join-Path $projectRoot $ResultDirectory }
$runner = Join-Path $PSScriptRoot "run_spider2_dbt_resumable.ps1"
$statePath = Join-Path $resultRoot "parallel_queue_state.json"
New-Item -ItemType Directory -Force -Path $resultRoot | Out-Null

foreach ($name in @("SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")) {
    if (-not (Get-Item -Path "Env:$name" -ErrorAction SilentlyContinue)) { throw "Missing $name in the worker environment." }
}
$preflight = Join-Path $resultRoot "preflight.json"
if (-not (Test-Path -LiteralPath $preflight)) {
    $env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"
    & python -m extraction.spider2_dbt.cli --root $env:SPIDER2_DBT_ROOT --dbt-executable $env:SPIDER2_DBT_EXECUTABLE --output $preflight
    if ($LASTEXITCODE -ne 0) { throw "Spider2-DBT parallel preflight failed." }
}
$localTaskIds = @((Get-Content -LiteralPath $preflight -Raw | ConvertFrom-Json).local_task_ids)
if ($TaskIds.Count) {
    $unknownTaskIds = @($TaskIds | Where-Object { $_ -notin $localTaskIds })
    if ($unknownTaskIds.Count) { throw "TaskIds contains task(s) without a local DuckDB database: $($unknownTaskIds -join ', ')" }
    $selected = @($TaskIds | Select-Object -Unique)
    $StartAt = 1
    $EndAt = $selected.Count
}
else {
    if ($EndAt -eq 0) { $EndAt = $localTaskIds.Count }
    if ($StartAt -lt 1 -or $EndAt -gt $localTaskIds.Count -or $StartAt -gt $EndAt) {
        throw "StartAt/EndAt must define a local Spider2-DBT range within 1..$($localTaskIds.Count)."
    }
    $selected = @($localTaskIds[($StartAt - 1)..($EndAt - 1)])
}
# Do not use ``@(...)`` around empty generic lists: PowerShell enumerates
# them and silently produces no partitions. ArrayList retains each list as
# one item until task IDs are assigned below.
$partitions = [System.Collections.ArrayList]::new()
for ($worker = 0; $worker -lt $WorkerCount; $worker++) {
    [void]$partitions.Add([System.Collections.Generic.List[string]]::new())
}
for ($index = 0; $index -lt $selected.Count; $index++) { $partitions[$index % $WorkerCount].Add($selected[$index]) }

function Quote-PowerShell([string]$Value) { return "'" + $Value.Replace("'", "''") + "'" }
function Merge-Stream([string]$Source, [string]$Destination) {
    if (-not (Test-Path -LiteralPath $Source)) { return }
    $known = [System.Collections.Generic.HashSet[string]]::new()
    if (Test-Path -LiteralPath $Destination) {
        foreach ($line in [IO.File]::ReadLines($Destination, [Text.UTF8Encoding]::new($false))) { [void]$known.Add($line) }
    }
    $parent = Split-Path -Parent $Destination
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    $append = [IO.StreamWriter]::new($Destination, $true, [Text.UTF8Encoding]::new($false))
    try {
        foreach ($line in [IO.File]::ReadLines($Source, [Text.UTF8Encoding]::new($false))) {
            if ($known.Add($line)) { $append.WriteLine($line) }
        }
    }
    finally { $append.Dispose() }
}

function Get-CanonicalRecoveryGaps {
    param(
        [string]$CanonicalRoot,
        [string[]]$TaskIds,
        [string[]]$ModelNames,
        [string[]]$BackendNames,
        [int]$MaxInfraRetries
    )

    $missing = [System.Collections.Generic.List[string]]::new()
    $infra = [System.Collections.Generic.List[string]]::new()
    $terminalInfra = [System.Collections.Generic.List[string]]::new()
    foreach ($modelName in $ModelNames) {
        foreach ($backendName in $BackendNames) {
            $stream = Join-Path $CanonicalRoot "$modelName/replicate-01/$backendName.jsonl"
            $latestByTask = @{}
            $infraAttemptsByTask = @{}
            $hasNonInfraByTask = @{}
            if (Test-Path -LiteralPath $stream) {
                foreach ($line in [IO.File]::ReadLines($stream, [Text.UTF8Encoding]::new($false))) {
                    try { $record = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json }
                    catch { continue }
                    $taskId = [string]$record.task_id
                    if ($TaskIds -contains $taskId) {
                        $latestByTask[$taskId] = $record
                        if ([string]$record.error_class -eq "infra_failure") {
                            $priorInfraAttempts = if ($infraAttemptsByTask.ContainsKey($taskId)) { [int]$infraAttemptsByTask[$taskId] } else { 0 }
                            $infraAttemptsByTask[$taskId] = 1 + $priorInfraAttempts
                        }
                        else {
                            # Match the task runner: any non-infrastructure record is a valid
                            # terminal attempt and must never be replaced by a later transport error.
                            $hasNonInfraByTask[$taskId] = $true
                        }
                    }
                }
            }
            foreach ($taskId in $TaskIds) {
                if (-not $latestByTask.ContainsKey($taskId)) {
                    [void]$missing.Add("$modelName/$backendName/$taskId")
                }
                elseif (-not $hasNonInfraByTask[$taskId] -and [string]$latestByTask[$taskId].error_class -eq "infra_failure") {
                    $identity = "$modelName/$backendName/$taskId"
                    # The child runner permits the first attempt plus MaxInfraRetries retries.
                    # Once exhausted, preserve the auditable infra record but let later stages run.
                    $infraAttemptCount = if ($infraAttemptsByTask.ContainsKey($taskId)) { [int]$infraAttemptsByTask[$taskId] } else { 0 }
                    if ($infraAttemptCount -ge ($MaxInfraRetries + 1)) {
                        [void]$terminalInfra.Add($identity)
                    }
                    else {
                        [void]$infra.Add($identity)
                    }
                }
            }
        }
    }
    return [pscustomobject]@{ missing = @($missing); infra = @($infra); terminal_infra = @($terminalInfra) }
}

function Stop-ProcessTree([int]$RootProcessId) {
    $processes = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
    $ids = [Collections.Generic.HashSet[int]]::new()
    [void]$ids.Add($RootProcessId)
    do {
        $added = $false
        foreach ($process in $processes) {
            if ($ids.Contains([int]$process.ParentProcessId) -and -not $ids.Contains([int]$process.ProcessId)) {
                [void]$ids.Add([int]$process.ProcessId)
                $added = $true
            }
        }
    } while ($added)
    foreach ($process in @($processes | Where-Object { $ids.Contains([int]$_.ProcessId) } | Sort-Object CreationDate -Descending)) {
        Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

function Copy-TaskSubmission([string]$SourceTask, [string]$DestinationTask) {
    if (-not (Test-Path -LiteralPath $SourceTask -PathType Container)) { return }
    New-Item -ItemType Directory -Force -Path $DestinationTask | Out-Null
    # Copy the task's files, not the task directory itself. Copy-Item nests the
    # source directory when the destination already exists, which previously
    # produced task/task/task duplicates and exhausted the result volume.
    Get-ChildItem -LiteralPath $SourceTask -File -Force | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $DestinationTask $_.Name) -Force
    }
}

function Merge-SubmissionMetadata {
    param(
        [Parameter(Mandatory = $true)][string]$SourceSubmission,
        [Parameter(Mandatory = $true)][string]$DestinationSubmission,
        [string[]]$TaskIds = @()
    )

    $sourceMetadata = Join-Path $SourceSubmission "results_metadata.jsonl"
    if (-not (Test-Path -LiteralPath $sourceMetadata -PathType Leaf)) { return }

    $allowed = $null
    if ($TaskIds.Count) {
        $allowed = [Collections.Generic.HashSet[string]]::new([string[]]$TaskIds)
    }
    $rowsById = @{}
    $destinationMetadata = Join-Path $DestinationSubmission "results_metadata.jsonl"
    foreach ($metadataPath in @($destinationMetadata, $sourceMetadata)) {
        if (-not (Test-Path -LiteralPath $metadataPath -PathType Leaf)) { continue }
        foreach ($line in [IO.File]::ReadLines($metadataPath, [Text.UTF8Encoding]::new($false))) {
            if (-not $line.Trim()) { continue }
            try { $row = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json }
            catch { continue }
            $taskId = [string]$row.instance_id
            if (-not $taskId -or ($null -ne $allowed -and -not $allowed.Contains($taskId))) { continue }
            if ($row.answer_or_path) { $rowsById[$taskId] = $row }
        }
    }
    if (-not $rowsById.Count) { return }

    New-Item -ItemType Directory -Force -Path $DestinationSubmission | Out-Null
    $temporary = "$destinationMetadata.$([Guid]::NewGuid().ToString('N')).tmp"
    $lines = @($rowsById.Keys | Sort-Object | ForEach-Object {
        $rowsById[$_] | ConvertTo-Json -Compress
    })
    [IO.File]::WriteAllLines($temporary, [string[]]$lines, [Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $temporary -Destination $destinationMetadata -Force
}

function Seed-WorkerFromCanonical {
    param(
        [Parameter(Mandatory = $true)][string]$WorkerRoot,
        [Parameter(Mandatory = $true)][string[]]$AssignedTaskIds
    )
    $assigned = [Collections.Generic.HashSet[string]]::new([string[]]$AssignedTaskIds)
    foreach ($model in $Models) {
        $safeModel = $model -replace "[^A-Za-z0-9._-]", "_"
        foreach ($replicate in @(1)) {
            $replicateLabel = "replicate-{0:D2}" -f $replicate
            foreach ($backend in $Backends) {
                $source = Join-Path $resultRoot "$safeModel/$replicateLabel/$backend.jsonl"
                if (-not (Test-Path -LiteralPath $source)) { continue }
                $destination = Join-Path $WorkerRoot "$safeModel/$replicateLabel/$backend.jsonl"
                $destinationParent = Split-Path -Parent $destination
                New-Item -ItemType Directory -Force -Path $destinationParent | Out-Null
                $known = [Collections.Generic.HashSet[string]]::new()
                if (Test-Path -LiteralPath $destination) {
                    foreach ($line in [IO.File]::ReadLines($destination, [Text.UTF8Encoding]::new($false))) {
                        [void]$known.Add($line)
                    }
                }
                $writer = [IO.StreamWriter]::new($destination, $true, [Text.UTF8Encoding]::new($false))
                try {
                    foreach ($line in [IO.File]::ReadLines($source, [Text.UTF8Encoding]::new($false))) {
                        try { $record = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json }
                        catch { continue }
                        if ($assigned.Contains([string]$record.task_id) -and $known.Add($line)) {
                            $writer.WriteLine($line)
                        }
                    }
                }
                finally { $writer.Dispose() }

                $sourceSubmission = Join-Path $resultRoot "$safeModel/$replicateLabel/$($backend)_submission"
                $destinationSubmission = Join-Path $WorkerRoot "$safeModel/$replicateLabel/$($backend)_submission"
                foreach ($taskId in $AssignedTaskIds) {
                    $sourceTask = Join-Path $sourceSubmission $taskId
                    if (Test-Path -LiteralPath $sourceTask) {
                        New-Item -ItemType Directory -Force -Path $destinationSubmission | Out-Null
                        Copy-TaskSubmission -SourceTask $sourceTask -DestinationTask (Join-Path $destinationSubmission $taskId)
                    }
                }
                Merge-SubmissionMetadata -SourceSubmission $sourceSubmission -DestinationSubmission $destinationSubmission -TaskIds $AssignedTaskIds
            }
        }
    }
}

$workerRoot = Join-Path $resultRoot "workers"
New-Item -ItemType Directory -Force -Path $workerRoot | Out-Null
$semaphore = $null
$semaphoreName = ""
if ($MaxActiveAgentTasks -gt 0) {
    if ($MaxActiveAgentTasks -gt $WorkerCount) { $MaxActiveAgentTasks = $WorkerCount }
    $semaphoreName = "DataFlowSpider2Dbt_$([Guid]::NewGuid().ToString('N'))"
    $created = $false
    $semaphore = [Threading.Semaphore]::new($MaxActiveAgentTasks, $MaxActiveAgentTasks, $semaphoreName, [ref]$created)
    if (-not $created) { throw "Could not create the Spider2-DBT agent concurrency semaphore." }
}
$jobs = @()
$mergeCompleted = $false
try {
    for ($worker = 0; $worker -lt $WorkerCount; $worker++) {
        if ($partitions[$worker].Count -eq 0) { continue }
        $label = "worker-{0:D2}" -f ($worker + 1)
        $root = Join-Path $workerRoot $label
        New-Item -ItemType Directory -Force -Path $root | Out-Null
        Seed-WorkerFromCanonical -WorkerRoot $root -AssignedTaskIds @($partitions[$worker])
        $quotedIds = ($partitions[$worker] | ForEach-Object { Quote-PowerShell $_ }) -join ", "
        $modelArgs = ($Models | ForEach-Object { Quote-PowerShell $_ }) -join ", "
        $backendArgs = ($Backends | ForEach-Object { Quote-PowerShell $_ }) -join ", "
        $semaphoreArgument = if ($semaphoreName) { " -ModelSemaphoreName $(Quote-PowerShell $semaphoreName)" } else { "" }
        $timeoutRetryArgument = if ($RetryHeadlessTimeouts) { " -RetryHeadlessTimeouts" } else { "" }
        $capacityStopArgument = if ($StopOnProviderCapacityFailure) { " -StopOnProviderCapacityFailure" } else { "" }
        $jsonModeArgument = if ($OurDisableProviderJsonMode) { " -OurDisableProviderJsonMode" } else { "" }
        $command = "& $(Quote-PowerShell $runner) -StartAt 1 -EndAt $($partitions[$worker].Count) -TaskIds @($quotedIds) -Models @($modelArgs) -Backends @($backendArgs) -MaxTurns $MaxTurns -OurAgentMode project_actions -OurMaxTurns $OurMaxTurns -OurMaxOutputTokens $OurMaxOutputTokens$jsonModeArgument -MaxInfraRetries $MaxInfraRetries$timeoutRetryArgument$capacityStopArgument -RequestTimeoutSeconds $RequestTimeoutSeconds -TransportRetries $TransportRetries -HeadlessTimeoutSeconds $TaskTimeoutSeconds -ConsecutiveInfraFailureLimit $ConsecutiveInfraFailureLimit$semaphoreArgument -ResultDirectory $(Quote-PowerShell $root) -RunLabel $(Quote-PowerShell $RunLabel)"
        $stdout = Join-Path $root "worker.stdout.log"
        $stderr = Join-Path $root "worker.stderr.log"
        $process = Start-Process -FilePath "powershell.exe" -WindowStyle Hidden -PassThru -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $command) -RedirectStandardOutput $stdout -RedirectStandardError $stderr
        $jobs += [PSCustomObject]@{ label = $label; process = $process; root = $root; task_ids = @($partitions[$worker]) }
    }

    @{ status = "running"; worker_count = $jobs.Count; agent_concurrency_limit = $MaxActiveAgentTasks; start_at = $StartAt; end_at = $EndAt; process_watchdog_seconds = $TaskTimeoutSeconds; model_step_limit = $MaxTurns; consecutive_infra_failure_limit = $ConsecutiveInfraFailureLimit; started_at_utc = (Get-Date).ToUniversalTime().ToString("o"); workers = @($jobs | ForEach-Object { @{ label = $_.label; process_id = $_.process.Id; task_ids = $_.task_ids } }) } |
        ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $statePath -Encoding utf8

    $jobs | ForEach-Object { $_.process.WaitForExit() }
    foreach ($job in $jobs) {
        foreach ($backend in $Backends) {
            $source = Join-Path $job.root "$($Models[0])/replicate-01/$backend.jsonl"
            $destination = Join-Path $resultRoot "$($Models[0])/replicate-01/$backend.jsonl"
            Merge-Stream -Source $source -Destination $destination
            $sourceSubmission = Join-Path $job.root "$($Models[0])/replicate-01/$($backend)_submission"
            $destinationSubmission = Join-Path $resultRoot "$($Models[0])/replicate-01/$($backend)_submission"
            if (Test-Path -LiteralPath $sourceSubmission) {
                New-Item -ItemType Directory -Force -Path $destinationSubmission | Out-Null
                Get-ChildItem -LiteralPath $sourceSubmission -Directory | ForEach-Object {
                    Copy-TaskSubmission -SourceTask $_.FullName -DestinationTask (Join-Path $destinationSubmission $_.Name)
                }
                Merge-SubmissionMetadata -SourceSubmission $sourceSubmission -DestinationSubmission $destinationSubmission
            }
        }
    }
    $mergeCompleted = $true
    $failed = @($jobs | Where-Object { $_.process.ExitCode -ne 0 })
    # A child runner uses a nonzero exit code for both infrastructure faults
    # and valid agent failures. Resume only when the merged canonical record is
    # actually missing or still ends in infra_failure; otherwise this batch is
    # complete and must not waste cycles re-launching no-op workers.
    $recoveryGaps = Get-CanonicalRecoveryGaps -CanonicalRoot $resultRoot -TaskIds $selected -ModelNames $Models -BackendNames $Backends -MaxInfraRetries $MaxInfraRetries
    $requiresRecovery = $recoveryGaps.missing.Count -gt 0 -or $recoveryGaps.infra.Count -gt 0
    # Keep assignments in the final snapshot too. The progress monitor must remain
    # useful after the parent process exits or a batch ends in partial failure.
    @{ status = if ($requiresRecovery) { "partial_failure" } else { "complete" }; worker_count = $jobs.Count; agent_concurrency_limit = $MaxActiveAgentTasks; start_at = $StartAt; end_at = $EndAt; process_watchdog_seconds = $TaskTimeoutSeconds; model_step_limit = $MaxTurns; consecutive_infra_failure_limit = $ConsecutiveInfraFailureLimit; completed_at_utc = (Get-Date).ToUniversalTime().ToString("o"); failed_workers = @($failed | ForEach-Object { $_.label }); recovery_missing = @($recoveryGaps.missing); recovery_infra = @($recoveryGaps.infra); terminal_infra = @($recoveryGaps.terminal_infra); workers = @($jobs | ForEach-Object { @{ label = $_.label; process_id = $null; task_ids = $_.task_ids } }) } |
        ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $statePath -Encoding utf8
    if ($requiresRecovery) { throw "Spider2-DBT still has $($recoveryGaps.missing.Count) missing and $($recoveryGaps.infra.Count) infrastructure-failed canonical records. Partial results were merged and can be resumed." }
    if ($recoveryGaps.terminal_infra.Count) { Write-Host "Spider2-DBT exhausted bounded infrastructure retries for $($recoveryGaps.terminal_infra.Count) record(s); retaining them for audit without treating them as model failures." -ForegroundColor Yellow }
    if ($failed.Count) { Write-Host "Spider2-DBT workers reported nonzero exits, but all canonical records are complete; valid agent failures will not be retried." -ForegroundColor Yellow }
    Write-Host "Spider2-DBT parallel batch $StartAt-$EndAt complete with $($jobs.Count) workers."
}
finally {
    foreach ($job in $jobs) {
        if (-not $job.process.HasExited) { Stop-ProcessTree -RootProcessId $job.process.Id }
        if ($mergeCompleted) {
            $workerModelRoot = Join-Path $job.root $Models[0]
            if (Test-Path -LiteralPath $workerModelRoot -PathType Container) {
                [IO.Directory]::Delete($workerModelRoot, $true)
            }
        }
    }
    if ($null -ne $semaphore) { $semaphore.Dispose() }
}
