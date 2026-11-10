param(
    [int]$StartAt = 1,
    [int]$EndAt = 300,
    [ValidateRange(1, 50)]
    [int]$BatchSize = 15,
    [ValidateRange(1, 8)]
    [int]$WorkerCount = 2,
    [ValidateRange(0, 600)]
    [int]$TaskTimeoutSeconds = 180,
    [ValidateRange(30, 600)]
    [int]$NativeMcpTimeoutSeconds = 150,
    [ValidateSet("action-json", "native-mcp")]
    [string]$CliAgentMode = "native-mcp",
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/bird_zcloud_deepseek_v4_flash_fair_r1_20260914",
    [string]$RunLabel = "bird_zcloud_deepseek_v4_flash_fair_r1_20260914",
    [string]$BirdAdkRoot = "D:\projects\Dataflow-Table\BIRD-Interact\BIRD-Interact-ADK",
    [int[]]$WaitForWorkerProcessIds = @(),
    [string]$InitialWorker2ResultDirectory,
    [switch]$SkipPreflight,
    [switch]$SkipIfAnyValidRecord,
    [switch]$SkipWorkerHistorySeed,
    [string]$Model = "deepseek-v4-flash",
    [string]$ServiceModel = "openai/deepseek-v4-flash",
    [ValidateSet("json_object", "prompt")]
    [string]$OurStructuredOutputMode = "prompt",
    [ValidateRange(1, 600)]
    [int]$HeadlessTimeoutSeconds = 90,
    [ValidateRange(1, 600)]
    [int]$OurTimeoutSeconds = 90
)

# Run two disjoint BIRD ranges at a time. Each range has its own official service
# stack, because BIRD stores state by task id while a task's three backends run.
$ErrorActionPreference = "Stop"

# A long-lived supervisor must not retain a revoked credential after the
# provider rotates the user-level BIRD key. Reload before it starts any local
# protocol bridge; child workers inherit this refreshed environment.
foreach ($name in @("BIRD_API_BASE", "BIRD_API_KEY")) {
    $saved = [Environment]::GetEnvironmentVariable($name, "User")
    if ($saved) { Set-Item -Path "Env:$name" -Value $saved }
}
if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY) {
    throw "The saved BIRD gateway configuration is missing. Run initialize_bird_eval_environment.ps1 first."
}

if ($StartAt -lt 1 -or $EndAt -gt 300 -or $StartAt -gt $EndAt) {
    throw "StartAt/EndAt must define an inclusive range within 1..300."
}

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$mainResultRoot = if ([System.IO.Path]::IsPathRooted($ResultDirectory)) {
    $ResultDirectory
}
else {
    Join-Path $projectRoot $ResultDirectory
}
$workerRoot = "${mainResultRoot}_workers"
$runner = Join-Path $PSScriptRoot "run_bird_deepseek_fair_formal.ps1"
$merger = Join-Path $PSScriptRoot "merge_bird_result_streams.ps1"
$bridgeLauncher = Join-Path $PSScriptRoot "start_bird_protocol_bridges.ps1"
$statePath = Join-Path $mainResultRoot "parallel_queue_state.json"
New-Item -ItemType Directory -Force -Path $mainResultRoot, $workerRoot | Out-Null

if ($WaitForWorkerProcessIds.Count -gt 0) {
    $priorWorkers = @($WaitForWorkerProcessIds | ForEach-Object {
        try { Get-Process -Id $_ -ErrorAction Stop }
        catch { throw "Cannot attach to existing BIRD worker process $_." }
    })
    Write-Host "Waiting for existing BIRD worker process(es): $($WaitForWorkerProcessIds -join ', ')."
    $priorWorkers | ForEach-Object { $_.WaitForExit() }
    $priorFailures = @($priorWorkers | Where-Object { $_.ExitCode -ne 0 })
    if ($priorFailures.Count -gt 0) {
        throw "An existing BIRD worker exited unexpectedly ($($priorFailures.Id -join ', ')); preserving results without scheduling a new batch."
    }
    if ($InitialWorker2ResultDirectory) {
        $initialWorker2Root = if ([System.IO.Path]::IsPathRooted($InitialWorker2ResultDirectory)) {
            $InitialWorker2ResultDirectory
        }
        else {
            Join-Path $projectRoot $InitialWorker2ResultDirectory
        }
        if (-not (Test-Path -LiteralPath $initialWorker2Root)) {
            throw "Initial isolated-worker result directory is missing: $initialWorker2Root"
        }
        & $merger -SourceResultDirectory $initialWorker2Root -TargetResultDirectory $mainResultRoot
    }
}

function Quote-Argument([string]$Value) {
    '"' + $Value.Replace('"', '\"') + '"'
}

function Test-BirdBatchReachedEnd([string]$OutputDirectory, [int]$RangeStart, [int]$RangeEnd) {
    $resolvedOutput = if ([System.IO.Path]::IsPathRooted($OutputDirectory)) {
        $OutputDirectory
    }
    else {
        Join-Path $projectRoot $OutputDirectory
    }
    $statusPath = Join-Path $resolvedOutput "batch_status_${RangeStart}_${RangeEnd}.json"
    if (-not (Test-Path -LiteralPath $statusPath)) { return $false }
    try {
        $status = Get-Content -LiteralPath $statusPath -Raw | ConvertFrom-Json
        return $status.start_at -eq $RangeStart -and $status.end_at -eq $RangeEnd -and -not [string]::IsNullOrWhiteSpace($status.completed_at_utc)
    }
    catch {
        return $false
    }
}

function Test-BirdWorkerServices(
    [int]$SystemPort,
    [int]$UserPort,
    [int]$DbPort
) {
    foreach ($port in $SystemPort, $UserPort, $DbPort) {
        try {
            $response = Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$port/health" -TimeoutSec 2
            if ($response.StatusCode -ne 200) { return $false }
        }
        catch {
            return $false
        }
    }
    return $true
}

function Start-BirdWorker(
    [string]$Name,
    [int]$RangeStart,
    [int]$RangeEnd,
    [int]$SystemPort,
    [int]$UserPort,
    [int]$DbPort,
    [string]$OutputDirectory,
    [string]$OutputLabel
) {
    $logDirectory = if ([System.IO.Path]::IsPathRooted($OutputDirectory)) {
        $OutputDirectory
    }
    else {
        Join-Path $projectRoot $OutputDirectory
    }
    $logPrefix = Join-Path $logDirectory "batch_${RangeStart}_${RangeEnd}"
    New-Item -ItemType Directory -Force -Path $OutputDirectory | Out-Null
    $arguments = @(
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", (Quote-Argument $runner),
        "-StartAt", $RangeStart, "-EndAt", $RangeEnd, "-BatchSize", $BatchSize,
        "-TaskTimeoutSeconds", $TaskTimeoutSeconds, "-NativeMcpTimeoutSeconds", $NativeMcpTimeoutSeconds,
        "-HeadlessTimeoutSeconds", $HeadlessTimeoutSeconds, "-OurTimeoutSeconds", $OurTimeoutSeconds,
        "-CliAgentMode", $CliAgentMode,
        "-Model", (Quote-Argument $Model), "-ServiceModel", (Quote-Argument $ServiceModel),
        "-OurStructuredOutputMode", $OurStructuredOutputMode,
        "-SystemAgentPort", $SystemPort, "-UserSimulatorPort", $UserPort, "-DbEnvironmentPort", $DbPort,
        "-BirdAdkRoot", (Quote-Argument $BirdAdkRoot),
        "-ResultDirectory", (Quote-Argument $OutputDirectory),
        "-RunLabel", (Quote-Argument $OutputLabel)
    )
    if ($SkipPreflight) { $arguments += "-SkipPreflight" }
    if ($SkipIfAnyValidRecord) { $arguments += "-SkipIfAnyValidRecord" }
    $process = Start-Process -FilePath "powershell.exe" -WorkingDirectory $projectRoot `
        -ArgumentList ($arguments -join " ") -PassThru `
        -RedirectStandardOutput "${logPrefix}.stdout.log" `
        -RedirectStandardError "${logPrefix}.stderr.log"

    # Stagger worker admission until its complete official service stack is
    # reachable. This prevents a transient WSL port collision from becoming a
    # model call that is guaranteed to fail with an infrastructure error.
    for ($attempt = 0; $attempt -lt 45; $attempt++) {
        if (Test-BirdWorkerServices -SystemPort $SystemPort -UserPort $UserPort -DbPort $DbPort) {
            return $process
        }
        if ($process.HasExited) {
            throw "Worker $Name exited before services on ports $SystemPort-$DbPort became healthy."
        }
        Start-Sleep -Seconds 1
    }
    if (-not $process.HasExited) {
        Stop-Process -Id $process.Id -Force
    }
    throw "Worker $Name did not make services on ports $SystemPort-$DbPort healthy within 45 seconds."
}

for ($waveStart = $StartAt; $waveStart -le $EndAt; $waveStart += ($WorkerCount * $BatchSize)) {
    # Bring up one shared bridge set before workers start. Without this barrier,
    # concurrent launchers can race for the same localhost ports.
    $global:LASTEXITCODE = $null
    & $bridgeLauncher -ReplaceExisting -ActionJsonModels @($Model)
    if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {
        throw "Could not prepare the shared BIRD protocol bridges."
    }

    $workers = @()
    for ($workerIndex = 0; $workerIndex -lt $WorkerCount; $workerIndex++) {
        $rangeStart = $waveStart + ($workerIndex * $BatchSize)
        if ($rangeStart -gt $EndAt) { break }
        $rangeEnd = [Math]::Min($rangeStart + $BatchSize - 1, $EndAt)
        $workerNumber = $workerIndex + 1
        $outputDirectory = if ($workerIndex -eq 0) {
            $ResultDirectory
        }
        else {
            Join-Path $workerRoot "worker${workerNumber}_${rangeStart}_${rangeEnd}"
        }
        $outputLabel = if ($workerIndex -eq 0) { $RunLabel } else { "${RunLabel}_worker${workerNumber}" }
        $portBase = 6000 + ($workerIndex * 100)
        $workers += [pscustomobject]@{
            Number = $workerNumber
            RangeStart = $rangeStart
            RangeEnd = $rangeEnd
            OutputDirectory = $outputDirectory
            OutputLabel = $outputLabel
            SystemPort = $portBase
            UserPort = $portBase + 1
            DbPort = $portBase + 2
            Process = $null
        }
    }

    $state = [ordered]@{
        status = "running"
        updated_at = (Get-Date).ToString("o")
        ranges = @($workers | ForEach-Object { "$($_.RangeStart)-$($_.RangeEnd)" })
    }
    $state | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $statePath -Encoding utf8

    foreach ($worker in $workers) {
        if ($worker.Number -gt 1 -and -not $SkipWorkerHistorySeed) {
            # Seed isolated streams with the canonical history so changing the
            # worker count or range partition never repeats valid model calls.
            $hasCanonicalRecords = @(Get-ChildItem -LiteralPath $mainResultRoot -Recurse -Filter '*.jsonl' -File -ErrorAction SilentlyContinue).Count -gt 0
            if ($hasCanonicalRecords) {
                & $merger -SourceResultDirectory $mainResultRoot -TargetResultDirectory $worker.OutputDirectory
            }
        }
        Write-Host "Starting worker $($worker.Number) for tasks $($worker.RangeStart)-$($worker.RangeEnd) on ports $($worker.SystemPort)-$($worker.DbPort)."
        $worker.Process = Start-BirdWorker -Name "worker$($worker.Number)" `
            -RangeStart $worker.RangeStart -RangeEnd $worker.RangeEnd `
            -SystemPort $worker.SystemPort -UserPort $worker.UserPort -DbPort $worker.DbPort `
            -OutputDirectory $worker.OutputDirectory -OutputLabel $worker.OutputLabel
        if ($workers.Count -gt 2) { Start-Sleep -Seconds 2 }
    }

    $workers | ForEach-Object { $_.Process.WaitForExit() }

    # Merge only after each isolated worker has stopped, so no JSONL file is
    # read while being appended. The merger is idempotent across resumed waves.
    foreach ($worker in @($workers | Where-Object { $_.Number -gt 1 })) {
        if (Test-Path -LiteralPath $worker.OutputDirectory) {
            & $merger -SourceResultDirectory $worker.OutputDirectory -TargetResultDirectory $mainResultRoot
        }
    }

    $incompleteWorkers = @($workers | Where-Object {
        -not (Test-BirdBatchReachedEnd $_.OutputDirectory $_.RangeStart $_.RangeEnd)
    })
    $exitCodes = [ordered]@{}
    foreach ($worker in $workers) { $exitCodes["worker$($worker.Number)"] = $worker.Process.ExitCode }
    if ($incompleteWorkers.Count -gt 0) {
        # A batch can finish normally while retaining bounded infra retries.
        # Preserve that state for the final recovery pass, but do not block
        # later disjoint task ranges that are still runnable.
        $state.status = "batch_wave_complete_with_pending_infra"
        $state.updated_at = (Get-Date).ToString("o")
        $state.worker_exit_codes = $exitCodes
        $state.incomplete_ranges = @($incompleteWorkers | ForEach-Object { "$($_.RangeStart)-$($_.RangeEnd)" })
        $state | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $statePath -Encoding utf8
        Write-Warning "One or more BIRD ranges retained pending infrastructure records; continuing later disjoint ranges."
    }

    if (@($workers | Where-Object { $_.Process.ExitCode -ne 0 }).Count -gt 0) {
        Write-Warning "A batch completed with pending infrastructure records; retaining them for the final resume pass."
    }

    $state.status = "batch_wave_complete"
    $state.updated_at = (Get-Date).ToString("o")
    $state.worker_exit_codes = $exitCodes
    $state | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $statePath -Encoding utf8
    Write-Host "Completed task ranges $(@($workers | ForEach-Object { "$($_.RangeStart)-$($_.RangeEnd)" }) -join ', ')."
}

@{ status = "complete"; updated_at = (Get-Date).ToString("o"); start_at = $StartAt; end_at = $EndAt } |
    ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding utf8
Write-Host "BIRD parallel queue completed through task $EndAt."
