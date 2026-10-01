param(
    [string]$PythonExecutable = "python",
    [int]$StartAt = 1,
    [int]$EndAt = 0,
    [int[]]$Replicates = @(1),
    [string[]]$Models = @("claude-sonnet-5"),
    [string[]]$Backends = @("our", "claude-code", "codex"),
    # Keep CLI agents' workspace-command budget aligned with Our's bounded
    # project-action budget so the three backends receive comparable room to
    # inspect, edit, validate, and submit a DBT project.
    [int]$MaxTurns = 16,
    [string]$OurAgentMode = "project_actions",
    [int]$OurMaxTurns = 16,
    # Zero leaves max_tokens unspecified for Our, avoiding an Our-only
    # generation ceiling when the comparison is action-budgeted instead.
    [ValidateRange(0, 100000)]
    [int]$OurMaxOutputTokens = 2400,
    [switch]$OurDisableProviderJsonMode,
    [int]$CompletionGraceTurns = 0,
    [int]$MaxInfraRetries = 2,
    [switch]$RetryHeadlessTimeouts,
    [double]$RequestTimeoutSeconds = 180,
    [int]$TransportRetries = 2,
    [ValidateRange(600, 7200)]
    [int]$HeadlessTimeoutSeconds = 1800,
    [int]$ConsecutiveInfraFailureLimit = 3,
    # Capacity rejection is known before a CLI can make a meaningful attempt.
    # Stop this worker immediately so it does not turn one provider outage into
    # two 600-second external-agent timeouts.
    [switch]$StopOnProviderCapacityFailure,
    # A named semaphore supplied by the parallel parent. It limits complete
    # agent tasks, not local DBT work, when a provider cannot admit every
    # worker at once. Empty keeps the standalone runner unchanged.
    [string]$ModelSemaphoreName = "",
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/spider2_dbt_large_scale",
    [string]$RunLabel = "spider2_dbt_large_scale",
    [string[]]$TaskIds = @(),
    [switch]$SkipPreflight
)

$ErrorActionPreference = "Stop"
# Keep model-generated SQL, task text, and Python child-process output on one
# encoding. Without this Windows can fall back to GBK and turn Unicode task
# content into an infrastructure failure before the scorer sees a candidate.
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
foreach ($name in @("SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")) {
    if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name))) {
        $saved = [Environment]::GetEnvironmentVariable($name, "User")
        if (-not [string]::IsNullOrWhiteSpace($saved)) {
            Set-Item -Path "Env:$name" -Value $saved
        }
    }
    if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name))) {
        throw "Set $name with initialize_spider2_dbt_eval_environment.ps1 before running."
    }
}

# The team gateway is commonly reachable directly while Windows routes HTTP
# through a local desktop proxy. Bypass that proxy only for the configured API
# host so long model responses are not terminated by the proxy read timeout.
$apiHost = ([Uri]$env:SPIDER2_DBT_API_BASE).Host
$noProxyEntries = @($env:NO_PROXY -split "," | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
if ($apiHost -notin $noProxyEntries) { $noProxyEntries += $apiHost }
$env:NO_PROXY = $noProxyEntries -join ","
$env:no_proxy = $env:NO_PROXY

if ($Replicates.Count -eq 0 -or $Models.Count -eq 0 -or $Backends.Count -eq 0) {
    throw "Replicates, Models, and Backends must all be non-empty."
}

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
# The queue passes absolute roots so that a parent process can keep all
# artifacts together. Preserve the existing relative-path behavior for
# ordinary direct use.
$resultRoot = if ([System.IO.Path]::IsPathRooted($ResultDirectory)) {
    $ResultDirectory
}
else {
    Join-Path $projectRoot $ResultDirectory
}
$env:PYTHONPATH = "$projectRoot/src;$projectRoot/packages/tableflow-bench/extraction/src"
New-Item -ItemType Directory -Force -Path $resultRoot | Out-Null
$preflightPath = Join-Path $resultRoot "preflight.json"
$consecutiveInfraFailures = 0

function Invoke-AgentTask {
    param([string[]]$Arguments)

    $semaphore = $null
    $acquired = $false
    try {
        if ($ModelSemaphoreName) {
            $semaphore = [Threading.Semaphore]::OpenExisting($ModelSemaphoreName)
            # Waiting for an available provider slot is not model time and
            # therefore should not consume the task's headless timeout.
            $acquired = $semaphore.WaitOne([TimeSpan]::FromSeconds($HeadlessTimeoutSeconds + 1800))
            if (-not $acquired) { throw "Timed out waiting for a Spider2-DBT agent concurrency slot." }
        }
        # Do not let the CLI's JSON progress lines become this function's
        # return value: callers need one integer exit code, while the lines
        # still belong in the worker stdout log for diagnostics.
        & $PythonExecutable @Arguments | ForEach-Object { Write-Host $_ }
        $exitCode = $LASTEXITCODE
        return $exitCode
    }
    finally {
        if ($acquired) { [void]$semaphore.Release() }
        if ($semaphore) { $semaphore.Dispose() }
    }
}

if (-not $SkipPreflight) {
    & $PythonExecutable -m extraction.spider2_dbt.cli `
        --root $env:SPIDER2_DBT_ROOT `
        --dbt-executable $env:SPIDER2_DBT_EXECUTABLE `
        --output $preflightPath
    if ($LASTEXITCODE -ne 0) { throw "Spider2-DBT preflight failed. Inspect $preflightPath before model calls." }
}
if (-not (Test-Path -LiteralPath $preflightPath)) { throw "Missing preflight report: $preflightPath" }
$localTaskIds = @((Get-Content -LiteralPath $preflightPath -Raw | ConvertFrom-Json).local_task_ids)
$taskIds = if ($TaskIds.Count -gt 0) {
    $unknown = @($TaskIds | Where-Object { $_ -notin $localTaskIds })
    if ($unknown.Count -gt 0) { throw "TaskIds contains task(s) without a local DuckDB database: $($unknown -join ', ')" }
    @($TaskIds)
}
else { $localTaskIds }
if ($EndAt -eq 0) { $EndAt = $taskIds.Count }
if ($StartAt -lt 1 -or $EndAt -gt $taskIds.Count -or $StartAt -gt $EndAt) {
    throw "StartAt/EndAt must define an inclusive range within 1..$($taskIds.Count)."
}

$combinations = @(foreach ($replicate in $Replicates) {
    foreach ($model in $Models) {
        foreach ($backend in $Backends) {
            [PSCustomObject]@{ Replicate = $replicate; Model = $model; Backend = $backend }
        }
    }
})
if ($combinations.Count -eq 0) {
    throw "No Spider2-DBT backend/model/replicate combinations were configured."
}
for ($taskNumber = $StartAt; $taskNumber -le $EndAt; $taskNumber++) {
    $taskId = $taskIds[$taskNumber - 1]
    $offset = ($taskNumber - 1) % $combinations.Count
    # Build the rotated order explicitly. Array slicing with a one-item range
    # can collapse to no pipeline output in some PowerShell hosts.
    $ordered = @()
    for ($index = 0; $index -lt $combinations.Count; $index++) {
        $ordered += $combinations[($offset + $index) % $combinations.Count]
    }
    foreach ($combo in $ordered) {
        $safeModel = $combo.Model -replace "[^A-Za-z0-9._-]", "_"
        $replicateLabel = "replicate-{0:D2}" -f $combo.Replicate
        $outputDirectory = Join-Path $resultRoot "$safeModel/$replicateLabel"
        $output = Join-Path $outputDirectory "$($combo.Backend).jsonl"
        $submission = Join-Path $outputDirectory "$($combo.Backend)_submission"
        $runId = "$RunLabel`_$safeModel`_$replicateLabel`_$($combo.Backend)"
        Write-Host "[$taskNumber/$($taskIds.Count)][$taskId][$($combo.Model)][$replicateLabel][$($combo.Backend)] starting/resuming"
        $turnBudget = if ($combo.Backend -eq "our") { $OurMaxTurns } else { $MaxTurns }
        $cliArguments = @(
            "-m", "extraction.spider2_dbt.cli",
            "--root", $env:SPIDER2_DBT_ROOT,
            "--dbt-executable", $env:SPIDER2_DBT_EXECUTABLE,
            "--output", $output,
            "--preflight-output", $preflightPath,
            "--backend", $combo.Backend,
            "--model", $combo.Model,
            "--run-id", $runId,
            "--submission-dir", $submission,
            "--task-id", $taskId,
            "--resume",
            "--max-turns", $turnBudget,
            "--completion-grace-turns", $CompletionGraceTurns,
            "--max-infra-retries", $MaxInfraRetries,
            "--request-timeout-seconds", $RequestTimeoutSeconds,
            # The 20-step model budget replaces the former 300-second quality
            # cutoff. Our keeps only per-request transport timeouts.
            "--task-timeout-seconds", 0,
            "--transport-retries", $TransportRetries,
            "--headless-timeout-seconds", $HeadlessTimeoutSeconds
        )
        if ($RetryHeadlessTimeouts) { $cliArguments += "--retry-headless-timeouts" }
        if ($combo.Backend -eq "our") {
            $cliArguments += @("--our-agent-mode", $OurAgentMode, "--our-max-output-tokens", $OurMaxOutputTokens)
            if ($OurDisableProviderJsonMode) { $cliArguments += "--our-disable-provider-json-mode" }
        }
        $lineCountBefore = if (Test-Path -LiteralPath $output) { @(Get-Content -LiteralPath $output).Count } else { 0 }
        $taskExitCode = Invoke-AgentTask -Arguments $cliArguments
        if ($taskExitCode -ne 0) {
            throw "$($combo.Backend)/$($combo.Model) task $taskNumber command failed with exit code $taskExitCode."
        }
        $lineCountAfter = if (Test-Path -LiteralPath $output) { @(Get-Content -LiteralPath $output).Count } else { 0 }
        if ($lineCountAfter -gt $lineCountBefore) {
            $latestRecord = Get-Content -LiteralPath $output -Tail 1 | ConvertFrom-Json
            if ($latestRecord.task_id -eq $taskId -and $latestRecord.error_class -eq "infra_failure") {
                if ($StopOnProviderCapacityFailure -and $latestRecord.error -match "system_cpu_overloaded|provider temporarily unavailable|model unavailable") {
                    throw "Spider2-DBT provider capacity rejected $($combo.Backend)/$($combo.Model); resume after the gateway recovers."
                }
                $consecutiveInfraFailures += 1
                if ($ConsecutiveInfraFailureLimit -gt 0 -and $consecutiveInfraFailures -ge $ConsecutiveInfraFailureLimit) {
                    throw "Spider2-DBT infrastructure circuit breaker opened after $consecutiveInfraFailures consecutive failures. Resume after the provider recovers."
                }
            }
            else {
                $consecutiveInfraFailures = 0
            }
        }
    }
}
Write-Host "Spider2-DBT completed through task $EndAt. Raw records and submissions: $resultRoot"
