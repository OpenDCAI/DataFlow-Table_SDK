param(
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/spider2_dbt_deepseek_r1_20260919/formal_parallel_r1",
    [string]$Model = "deepseek-v4-flash",
    [string]$Spider2DbtRoot = "",
    [ValidateRange(5, 3600)]
    [int]$RefreshSeconds = 60,
    # Follow the shared r2/r3 queue instead of staying pinned to one Spider
    # result directory. The monitor remains read-only.
    [string]$FollowQueueDirectory = "",
    [switch]$SkipOfficialScore,
    [switch]$Once
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultRoot = if ([IO.Path]::IsPathRooted($ResultDirectory)) {
    $ResultDirectory
}
else {
    Join-Path $projectRoot $ResultDirectory
}
$statePath = Join-Path $resultRoot "parallel_queue_state.json"
$supervisorStatePath = Join-Path $resultRoot "evaluation_supervisor_state.json"
$followQueueStatePath = if ($FollowQueueDirectory) {
    if ([IO.Path]::IsPathRooted($FollowQueueDirectory)) { Join-Path $FollowQueueDirectory "queue_state.json" }
    else { Join-Path $projectRoot "$FollowQueueDirectory/queue_state.json" }
}
$script:followedStage = ""
$sourceRoot = Join-Path $projectRoot "packages/tableflow-bench/extraction/src"

if (-not $Spider2DbtRoot) {
    $Spider2DbtRoot = $env:SPIDER2_DBT_ROOT
}
if (-not $Spider2DbtRoot) {
    $Spider2DbtRoot = [Environment]::GetEnvironmentVariable("SPIDER2_DBT_ROOT", "User")
}
if ($Spider2DbtRoot) {
    try { $Spider2DbtRoot = (Resolve-Path -LiteralPath $Spider2DbtRoot).Path }
    catch { $Spider2DbtRoot = "" }
}

# Cache scorer outputs until a worker writes a new submission artifact. The
# official matcher is local but should not compete with the active evaluators.
$script:officialScoreCache = @{}

function Update-FollowedResultRoot {
    if (-not $followQueueStatePath) { return $true }
    try {
        $queue = Get-Content -LiteralPath $followQueueStatePath -Raw | ConvertFrom-Json
        $stage = [string]$queue.stage
        $directories = @{
            "spider-r2" = "spider2_dbt_deepseek_formal_r2_harness20_20260927"
            "spider-r3" = "spider2_dbt_deepseek_formal_r3_harness20_20260927"
        }
        if (-not $directories.ContainsKey($stage)) {
            $script:followedStage = $stage
            return $false
        }
        $nextRoot = Join-Path $projectRoot "packages/tableflow-bench/extraction/results/$($directories[$stage])"
        if ($nextRoot -ne $script:resultRoot) {
            $script:resultRoot = $nextRoot
            $script:statePath = Join-Path $nextRoot "parallel_queue_state.json"
            $script:supervisorStatePath = Join-Path $nextRoot "evaluation_supervisor_state.json"
            $script:officialScoreCache = @{}
        }
        $script:followedStage = $stage
        return $true
    }
    catch {
        $script:followedStage = "queue state unavailable"
        return $false
    }
}

function Convert-ToDateTimeOffset {
    param($Value)

    if ($Value -is [DateTime]) { return [DateTimeOffset]::new([DateTime]$Value) }
    return [DateTimeOffset]::Parse([string]$Value)
}

function Get-LatestRecords {
    param([string]$WorkerRoot)

    $records = @()
    Get-ChildItem -LiteralPath $WorkerRoot -Recurse -Filter "*.jsonl" -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -in @("our.jsonl", "claude-code.jsonl", "codex.jsonl") } |
        ForEach-Object {
            $latest = @{}
            try {
                $lines = [IO.File]::ReadLines($_.FullName, [Text.UTF8Encoding]::new($false))
                foreach ($line in $lines) {
                    if ([string]::IsNullOrWhiteSpace($line)) { continue }
                    try { $row = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json }
                    catch { continue }
                    if ($row.task_id) { $latest[[string]$row.task_id] = $row }
                }
            }
            catch { continue }
            $records += @($latest.Values)
        }
    return @($records)
}

function Get-LiveLatestRecords {
    param([string]$Root)

    $latest = @{}
    Get-ChildItem -LiteralPath $Root -Recurse -Filter "*.jsonl" -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -in @("our.jsonl", "claude-code.jsonl", "codex.jsonl") } |
        Sort-Object LastWriteTimeUtc |
        ForEach-Object {
            $backend = $_.BaseName
            try {
                foreach ($line in [IO.File]::ReadLines($_.FullName, [Text.UTF8Encoding]::new($false))) {
                    if ([string]::IsNullOrWhiteSpace($line)) { continue }
                    try { $row = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json }
                    catch { continue }
                    if (-not $row.task_id) { continue }
                    $resolvedBackend = if ($row.backend) { [string]$row.backend } else { $backend }
                    $latest["$resolvedBackend::$($row.task_id)"] = $row
                }
            }
            catch { }
        }
    return @($latest.Values)
}

function Get-LatestActivity {
    param([string]$WorkerRoot)

    $log = Join-Path $WorkerRoot "worker.stdout.log"
    if (-not (Test-Path -LiteralPath $log)) { return "waiting for worker log" }
    try {
        $stream = [IO.File]::Open($log, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
        $reader = [IO.StreamReader]::new($stream, [Text.UTF8Encoding]::new($false), $true)
        try {
            $line = $null
            while (($candidate = $reader.ReadLine()) -ne $null) {
                if ($candidate -match "starting/resuming") { $line = $candidate }
            }
        }
        finally {
            $reader.Dispose()
            $stream.Dispose()
        }
    }
    catch { return "worker log is being initialized" }
    if ($line) { return $line.Trim() }
    return "initializing"
}

function Get-WorkerExpectedTaskCount {
    param($Worker, [string]$WorkerRoot)

    $assigned = @($Worker.task_ids).Count
    if ($assigned -gt 0) { return $assigned }

    # Older queue snapshots retained only final status. Recover the worker's
    # assigned task count from its resumable-run log rather than hiding its
    # partial results from the monitor.
    $log = Join-Path $WorkerRoot "worker.stdout.log"
    if (Test-Path -LiteralPath $log) {
        try {
            $matches = @([regex]::Matches([IO.File]::ReadAllText($log), "\[(\d+)/(\d+)\]"))
            if ($matches.Count) {
                return [int](($matches | ForEach-Object { [int]$_.Groups[2].Value } | Measure-Object -Maximum).Maximum)
            }
        }
        catch { }
    }
    return 0
}

function Get-LatestResultWrite {
    param([string]$WorkerRoot)

    $latest = Get-ChildItem -LiteralPath $WorkerRoot -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Extension -eq ".jsonl" -or $_.Name -eq "worker.stdout.log" } |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1
    if (-not $latest) { return "no result written yet" }
    return ("{0} ({1})" -f $latest.LastWriteTime.ToString("HH:mm:ss"), $latest.Name)
}

function Test-WorkerRunning {
    param($Worker, [string]$WorkerRoot)

    if ($Worker.process_id -and (Get-Process -Id $Worker.process_id -ErrorAction SilentlyContinue)) { return $true }
    $needle = $WorkerRoot.ToLowerInvariant()
    return [bool]@(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.CommandLine -and $_.CommandLine.ToLowerInvariant().Contains($needle)
    })[0]
}

function Get-WorkerExecutionStatus {
    param($Worker, [string]$WorkerRoot)

    if (-not (Test-WorkerRunning -Worker $Worker -WorkerRoot $WorkerRoot)) { return "STOPPED" }
    $needle = $WorkerRoot.ToLowerInvariant()
    $activeTask = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -eq "python.exe" -and $_.CommandLine -and
        $_.CommandLine.ToLowerInvariant().Contains($needle) -and
        $_.CommandLine.Contains("extraction.spider2_dbt.cli")
    })[0]
    if ($activeTask) { return "ACTIVE" }
    return "WAITING_SLOT"
}

function Get-OfficialScore {
    param([string]$SubmissionDirectory)

    if ($SkipOfficialScore -or -not $Spider2DbtRoot) { return $null }
    $metadata = Join-Path $SubmissionDirectory "results_metadata.jsonl"
    if (-not (Test-Path -LiteralPath $metadata)) { return $null }

    $item = Get-Item -LiteralPath $metadata
    if ($item.Length -eq 0) {
        return [pscustomobject]@{ submitted = 0; correct = 0; accuracy = 0.0; error = $null }
    }
    $stamp = "{0}:{1}" -f $item.LastWriteTimeUtc.Ticks, $item.Length
    $cached = $script:officialScoreCache[$SubmissionDirectory]
    if ($cached -and $cached.stamp -eq $stamp) { return $cached.result }
    $submissionName = Split-Path -Leaf $SubmissionDirectory
    $backendName = $submissionName -replace "_submission$", ""
    $persistentCache = Join-Path (Split-Path -Parent $SubmissionDirectory) ("{0}_official_score.json" -f $backendName)
    if (Test-Path -LiteralPath $persistentCache) {
        $cacheItem = Get-Item -LiteralPath $persistentCache
        if ($cacheItem.LastWriteTimeUtc -ge $item.LastWriteTimeUtc) {
            try {
                $result = Get-Content -LiteralPath $persistentCache -Raw -Encoding UTF8 | ConvertFrom-Json
                $result | Add-Member -NotePropertyName error -NotePropertyValue $null -Force
                $script:officialScoreCache[$SubmissionDirectory] = @{ stamp = $stamp; result = $result }
                return $result
            }
            catch { }
        }
    }

    $previousPythonPath = $env:PYTHONPATH
    $env:PYTHONPATH = if ($previousPythonPath) { "$sourceRoot;$previousPythonPath" } else { $sourceRoot }
    $python = @'
import json
import sys
from extraction.spider2_dbt.score import score_submission
result = score_submission(spider2_dbt_root=sys.argv[1], submission_dir=sys.argv[2])
print(json.dumps({key: value for key, value in result.items() if key != "rows"}))
'@
    try {
        $output = @(& python -c $python $Spider2DbtRoot $SubmissionDirectory 2>&1)
        if ($LASTEXITCODE -ne 0) {
            $result = [pscustomobject]@{ submitted = 0; correct = 0; accuracy = 0.0; error = (($output | Out-String).Trim()) }
        }
        else {
            $jsonLine = @($output | ForEach-Object { "$($_)" } | Where-Object { $_.TrimStart().StartsWith("{") } | Select-Object -Last 1)
            if (-not $jsonLine) { throw "Official scorer did not return JSON." }
            $result = $jsonLine | ConvertFrom-Json
            $result | Add-Member -NotePropertyName error -NotePropertyValue $null -Force
        }
    }
    catch {
        $result = [pscustomobject]@{ submitted = 0; correct = 0; accuracy = 0.0; error = $_.Exception.Message }
    }
    finally {
        $env:PYTHONPATH = $previousPythonPath
    }
    $script:officialScoreCache[$SubmissionDirectory] = @{ stamp = $stamp; result = $result }
    if (-not $result.error) {
        $result | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $persistentCache -Encoding UTF8
    }
    return $result
}

function Get-WorkerOfficialScores {
    param([string]$WorkerRoot)

    $scores = @{}
    foreach ($backend in @("our", "claude-code", "codex")) {
        $submission = Get-ChildItem -LiteralPath $WorkerRoot -Recurse -Directory -Filter ("{0}_submission" -f $backend) -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($submission) { $scores[$backend] = Get-OfficialScore -SubmissionDirectory $submission.FullName }
    }
    return $scores
}

function Get-LiveOfficialScores {
    param([string]$CanonicalRoot, [array]$Workers)

    $scores = @{}
    $canonicalScores = Get-WorkerOfficialScores -WorkerRoot $CanonicalRoot
    foreach ($backend in @("our", "claude-code", "codex")) {
        $canonicalSubmission = Join-Path $CanonicalRoot ("{0}_submission" -f $backend)
        $submissionDirs = @()
        foreach ($worker in $Workers) {
            $workerRoot = Join-Path $resultRoot "workers/$($worker.label)"
            $submission = Get-ChildItem -LiteralPath $workerRoot -Recurse -Directory -Filter ("{0}_submission" -f $backend) -ErrorAction SilentlyContinue |
                Select-Object -First 1
            if ($submission -and (Test-Path -LiteralPath (Join-Path $submission.FullName "results_metadata.jsonl"))) {
                $submissionDirs += $submission.FullName
            }
        }
        $baseScore = $canonicalScores[$backend]
        if ($null -eq $baseScore) {
            $baseScore = [pscustomobject]@{ submitted = 0; correct = 0; accuracy = 0.0; error = $null }
        }
        if ($SkipOfficialScore -or -not $Spider2DbtRoot -or -not $submissionDirs.Count) {
            $scores[$backend] = $baseScore
            continue
        }

        $metadataPaths = @($submissionDirs | ForEach-Object { Join-Path $_ "results_metadata.jsonl" })
        $canonicalMetadata = Join-Path $canonicalSubmission "results_metadata.jsonl"
        if (Test-Path -LiteralPath $canonicalMetadata) { $metadataPaths = @($canonicalMetadata) + $metadataPaths }
        $stamp = ($metadataPaths | ForEach-Object {
            $item = Get-Item -LiteralPath $_
            "{0}:{1}:{2}" -f $_, $item.LastWriteTimeUtc.Ticks, $item.Length
        }) -join "|"
        $cacheKey = "live::$backend"
        $cached = $script:officialScoreCache[$cacheKey]
        if ($cached -and $cached.stamp -eq $stamp) {
            $scores[$backend] = $cached.result
            continue
        }

        $previousPythonPath = $env:PYTHONPATH
        $env:PYTHONPATH = if ($previousPythonPath) { "$sourceRoot;$previousPythonPath" } else { $sourceRoot }
        $scoreArguments = @(
            "-m", "extraction.spider2_dbt.score",
            "--root", $Spider2DbtRoot,
            "--union"
        )
        foreach ($submissionDir in $submissionDirs) {
            $scoreArguments += @("--submission-dir", $submissionDir)
        }
        if (Test-Path -LiteralPath $canonicalMetadata) {
            $scoreArguments += @("--exclude-task-metadata", $canonicalMetadata)
        }
        $result = $null
        $lastScorerError = ""
        try {
            # A worker rewrites results_metadata.jsonl after each task. Retry
            # a transient partial-file read instead of caching a false zero.
            for ($scorerAttempt = 1; $scorerAttempt -le 3; $scorerAttempt++) {
                try {
                    $output = @(& python @scoreArguments 2>&1)
                    if ($LASTEXITCODE -ne 0) {
                        throw (($output | Out-String).Trim())
                    }
                    $jsonLine = @($output | ForEach-Object { "$($_)" } | Where-Object { $_.TrimStart().StartsWith("{") } | Select-Object -Last 1)
                    if (-not $jsonLine) { throw "Official union scorer did not return JSON." }
                    $result = $jsonLine | ConvertFrom-Json
                    $result | Add-Member -NotePropertyName error -NotePropertyValue $null -Force
                    break
                }
                catch {
                    $lastScorerError = $_.Exception.Message
                    if ($scorerAttempt -lt 3) { Start-Sleep -Milliseconds 250 }
                }
            }
            if ($null -eq $result) {
                $result = [pscustomobject]@{ submitted = 0; correct = 0; accuracy = 0.0; error = $lastScorerError }
            }
        }
        finally {
            $env:PYTHONPATH = $previousPythonPath
        }
        $combinedError = @($baseScore.error, $result.error) | Where-Object { $_ }
        $combined = [pscustomobject]@{
            submitted = [int]$baseScore.submitted + [int]$result.submitted
            correct = [int]$baseScore.correct + [int]$result.correct
            accuracy = 0.0
            error = if ($combinedError.Count) { $combinedError -join " | " } else { $null }
        }
        if ($combined.submitted) { $combined.accuracy = $combined.correct / $combined.submitted }
        if (-not $combined.error) {
            $script:officialScoreCache[$cacheKey] = @{ stamp = $stamp; result = $combined }
        }
        elseif ($cached -and -not $cached.result.error) {
            # Keep the latest trustworthy score visible while a concurrent
            # metadata write is retried on the next refresh.
            $combined = [pscustomobject]@{
                submitted = [int]$cached.result.submitted
                correct = [int]$cached.result.correct
                accuracy = [double]$cached.result.accuracy
                error = "Live scorer is retrying a concurrent metadata update; showing the previous valid score."
            }
        }
        $scores[$backend] = $combined
    }
    return $scores
}

function Write-Progress {
    if (-not (Update-FollowedResultRoot)) {
        try { Clear-Host } catch { }
        Write-Host "Spider2-DBT evaluation progress" -ForegroundColor Cyan
        Write-Host (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
        Write-Host "Queue stage: $script:followedStage" -ForegroundColor Yellow
        Write-Host "No active Spider stage. This detailed monitor will switch back automatically when a Spider stage starts." -ForegroundColor DarkGray
        return
    }
    if (-not (Test-Path -LiteralPath $statePath)) {
        throw "Missing queue state: $statePath"
    }
    $state = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
    $workers = @($state.workers | Where-Object { $null -ne $_ })
    if (-not $workers.Count) {
        # Read-only compatibility for queue state written by an earlier runner
        # version that omitted worker metadata after a partial completion.
        $workers = @(Get-ChildItem -LiteralPath (Join-Path $resultRoot "workers") -Directory -ErrorAction SilentlyContinue |
            Sort-Object Name |
            ForEach-Object { [pscustomobject]@{ label = $_.Name; process_id = $null; task_ids = @() } })
    }
    $totals = @{ expected = 0; recorded = 0; success = 0; agent_failure = 0; infra_failure = 0 }
    $official = @{
        "our" = @{ correct = 0; submitted = 0; errors = @() }
        "claude-code" = @{ correct = 0; submitted = 0; errors = @() }
        "codex" = @{ correct = 0; submitted = 0; errors = @() }
    }

    # Non-interactive hosts have no cursor handle, but should still be able
    # to render a one-shot status snapshot.
    try { Clear-Host } catch { }
    Write-Host "Spider2-DBT evaluation progress" -ForegroundColor Cyan
    Write-Host (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
    $watchdog = if ($state.process_watchdog_seconds) { $state.process_watchdog_seconds } else { $state.task_timeout_seconds }
    $timeoutLabel = if ($watchdog) { "$($watchdog)s infra watchdog" } else { "not recorded" }
    $stepLabel = if ($state.model_step_limit) { " | model steps: $($state.model_step_limit)" } else { "" }
    $concurrencyLabel = if ($state.agent_concurrency_limit -gt 0) { "$($state.agent_concurrency_limit) active agent tasks" } else { "unlimited agent tasks" }
    Write-Host "Run state: $($state.status) | workers: $($workers.Count) | $timeoutLabel$stepLabel | $concurrencyLabel"
    Write-Host "Results: $resultRoot" -ForegroundColor DarkGray
    if (Test-Path -LiteralPath $supervisorStatePath) {
        try {
            $supervisor = Get-Content -LiteralPath $supervisorStatePath -Raw | ConvertFrom-Json
            $detail = if ($supervisor.detail) { " | $($supervisor.detail)" } else { "" }
            Write-Host "Supervisor: $($supervisor.status) | checked $($supervisor.updated_at_utc)$detail" -ForegroundColor Yellow
        }
        catch {
            Write-Host "Supervisor: state file is being updated" -ForegroundColor Yellow
        }
    }
    Write-Host ""

    foreach ($worker in $workers) {
        $workerRoot = Join-Path $resultRoot "workers/$($worker.label)"
        $records = Get-LatestRecords -WorkerRoot $workerRoot
        $expected = (Get-WorkerExpectedTaskCount -Worker $worker -WorkerRoot $workerRoot) * 3
        $success = @($records | Where-Object { -not $_.error_class }).Count
        $agentFailure = @($records | Where-Object { $_.error_class -eq "agent_failure" }).Count
        $infraFailure = @($records | Where-Object { $_.error_class -eq "infra_failure" }).Count
        $recorded = $records.Count
        $status = Get-WorkerExecutionStatus -Worker $worker -WorkerRoot $workerRoot
        $color = switch ($status) {
            "ACTIVE" { "Green" }
            "WAITING_SLOT" { "Cyan" }
            default { "Yellow" }
        }
        $percent = if ($expected) { [Math]::Floor(100 * $recorded / $expected) } else { 0 }
        Write-Host ("{0} {1,-7} {2,3}%  records {3,2}/{4,2}  delivered {5,2}  agent-fail {6,2}  infra {7,2}" -f $worker.label, $status, $percent, $recorded, $expected, $success, $agentFailure, $infraFailure) -ForegroundColor $color
        Write-Host ("  {0}" -f (Get-LatestActivity -WorkerRoot $workerRoot)) -ForegroundColor DarkGray
        Write-Host ("  last write: {0}" -f (Get-LatestResultWrite -WorkerRoot $workerRoot)) -ForegroundColor DarkGray
        $totals.expected += $expected
        $totals.recorded += $recorded
        $totals.success += $success
        $totals.agent_failure += $agentFailure
        $totals.infra_failure += $infraFailure
    }

    # Worker directories are transient scratch space and are compacted after
    # each recovery cycle. Use the canonical merged streams for accumulated
    # progress so a completed merge never makes the monitor fall back to zero.
    $safeModel = $Model -replace "[^A-Za-z0-9._-]", "_"
    $canonicalRoot = Join-Path $resultRoot "$safeModel/replicate-01"
    $canonicalRecords = Get-LiveLatestRecords -Root $resultRoot
    $canonicalTotals = @{ expected = 201; recorded = $canonicalRecords.Count; success = 0; agent_failure = 0; infra_failure = 0 }
    $canonicalTotals.success = @($canonicalRecords | Where-Object { -not $_.error_class }).Count
    $canonicalTotals.agent_failure = @($canonicalRecords | Where-Object { $_.error_class -eq "agent_failure" }).Count
    $canonicalTotals.infra_failure = @($canonicalRecords | Where-Object { $_.error_class -eq "infra_failure" }).Count
    $deliveredByBackend = @{}
    foreach ($backend in @("our", "claude-code", "codex")) {
        $deliveredByBackend[$backend] = @(
            $canonicalRecords | Where-Object { $_.backend -eq $backend -and -not $_.error_class }
        ).Count
    }
    $canonicalScores = Get-LiveOfficialScores -CanonicalRoot $canonicalRoot -Workers $workers

    $overall = if ($canonicalTotals.expected) { [Math]::Floor(100 * $canonicalTotals.recorded / $canonicalTotals.expected) } else { 0 }
    Write-Host ""
    Write-Host ("ACCUMULATED {0}%  records {1}/{2}  delivered {3} (all backends)  agent-fail {4}  infra {5}" -f $overall, $canonicalTotals.recorded, $canonicalTotals.expected, $canonicalTotals.success, $canonicalTotals.agent_failure, $canonicalTotals.infra_failure) -ForegroundColor Cyan
    Write-Host ("Delivered by backend: our {0} | claude-code {1} | codex {2}" -f $deliveredByBackend["our"], $deliveredByBackend["claude-code"], $deliveredByBackend["codex"]) -ForegroundColor DarkCyan
    $ledgerRoot = Join-Path $resultRoot "usage-ledger"
    if (Test-Path -LiteralPath $ledgerRoot) {
        $usage = @{ requests = 0; errors = 0; input = 0L; output = 0L; cached = 0L; cost = 0.0 }
        $cycleUsage = @{ requests = 0; errors = 0; input = 0L; output = 0L; cached = 0L; cost = 0.0 }
        $cycleStarted = $null
        if ($state.started_at_utc) {
            try { $cycleStarted = Convert-ToDateTimeOffset $state.started_at_utc }
            catch { }
        }
        Get-ChildItem -LiteralPath $ledgerRoot -Filter "*.jsonl" -File -ErrorAction SilentlyContinue | ForEach-Object {
            # The forwarder may briefly hold its append-only ledger open.
            # Skip that refresh rather than surfacing a monitor-only error.
            try {
                foreach ($line in [IO.File]::ReadLines($_.FullName, [Text.UTF8Encoding]::new($false))) {
                    try { $event = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json }
                    catch { continue }
                    $usage.requests += 1
                    if ([string]$event.status -ne "200") { $usage.errors += 1 }
                    $usage.input += [long]$event.input_tokens
                    $usage.output += [long]$event.output_tokens
                    $usage.cached += [long]$event.cached_input_tokens
                    $usage.cost += [double]$event.estimated_cost_usd
                    if ($cycleStarted -and $event.timestamp_utc) {
                        try { $eventTime = Convert-ToDateTimeOffset $event.timestamp_utc }
                        catch { $eventTime = $null }
                        if ($eventTime -and $eventTime -ge $cycleStarted) {
                            $cycleUsage.requests += 1
                            if ([string]$event.status -ne "200") { $cycleUsage.errors += 1 }
                            $cycleUsage.input += [long]$event.input_tokens
                            $cycleUsage.output += [long]$event.output_tokens
                            $cycleUsage.cached += [long]$event.cached_input_tokens
                            $cycleUsage.cost += [double]$event.estimated_cost_usd
                        }
                    }
                }
            }
            catch [IO.IOException] { }
        }
        Write-Host ("Estimated API cost: current resume USD {0:N4} | run total USD {1:N4}" -f $cycleUsage.cost, $usage.cost) -ForegroundColor Green
        Write-Host ("API ledger total: {0} requests ({1} errors) | input {2:N0} | output {3:N0} | cached {4:N0}" -f $usage.requests, $usage.errors, $usage.input, $usage.output, $usage.cached) -ForegroundColor DarkGreen
    }
    if ($SkipOfficialScore) {
        Write-Host "Official scoring is disabled for this monitor. Ctrl+C closes this monitor only." -ForegroundColor DarkGray
    }
    elseif (-not $Spider2DbtRoot) {
        Write-Host "Official scoring unavailable: set SPIDER2_DBT_ROOT or pass -Spider2DbtRoot. Ctrl+C closes this monitor only." -ForegroundColor Yellow
    }
    else {
        $assignedPerBackend = 67
        Write-Host ""
        Write-Host "Official DuckDB-match accuracy (current partial run)" -ForegroundColor Cyan
        foreach ($backend in @("our", "claude-code", "codex")) {
            $score = $canonicalScores[$backend]
            if ($null -eq $score) { $score = @{ correct = 0; submitted = 0; errors = @() } }
            $overallAccuracy = if ($assignedPerBackend) { 100 * $score.correct / $assignedPerBackend } else { 0 }
            $submittedAccuracy = if ($score.submitted) { 100 * $score.correct / $score.submitted } else { 0 }
            Write-Host ("{0,-12} {1}/{2} = {3:N1}% overall | delivered {4}, submitted/scored {5}, candidate accuracy {6:N1}%" -f $backend, $score.correct, $assignedPerBackend, $overallAccuracy, $deliveredByBackend[$backend], $score.submitted, $submittedAccuracy) -ForegroundColor White
            if ($score.error) {
                Write-Host ("  scorer warning: {0}" -f $score.error) -ForegroundColor Yellow
            }
        }
        Write-Host "Overall treats unfinished/unsubmitted tasks as not yet correct. During an active write, submitted/scored may briefly trail delivered by one record." -ForegroundColor DarkGray
        Write-Host "Ctrl+C closes this monitor only." -ForegroundColor DarkGray
    }
}

do {
    Write-Progress
    if (-not $Once) { Start-Sleep -Seconds $RefreshSeconds }
} while (-not $Once)
