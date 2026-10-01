param(
    [string]$QueueDirectory = "packages/tableflow-bench/extraction/results/deepseek_remaining_r2_r3_queue_20260927",
    # Eight is the tested BIRD runner limit. Each worker starts a separate
    # official service stack, so raising this requires a separate capacity test.
    [ValidateRange(1, 8)]
    [int]$BirdWorkerCount = 8,
    [ValidateRange(2, 16)]
    [int]$SpiderWorkerCount = 2,
    [ValidateRange(1, 10)]
    [int]$MaxRecoveryAttempts = 5,
    [ValidateRange(15, 600)]
    [int]$InitialRecoveryDelaySeconds = 60
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$queueRoot = if ([IO.Path]::IsPathRooted($QueueDirectory)) { $QueueDirectory } else { Join-Path $projectRoot $QueueDirectory }
$queueRunner = Join-Path $PSScriptRoot "run_deepseek_remaining_r2_r3.ps1"
$queueStatePath = Join-Path $queueRoot "queue_state.json"
$daemonStatePath = Join-Path $queueRoot "guardian_state.json"
New-Item -ItemType Directory -Force -Path $queueRoot | Out-Null

$created = $false
$mutex = [Threading.Mutex]::new($true, "DataFlowDeepSeekR2R3Guardian", [ref]$created)
if (-not $created) {
    throw "A DeepSeek r2/r3 guardian is already running on this machine."
}

function Read-QueueState {
    try {
        if (Test-Path -LiteralPath $queueStatePath) {
            return Get-Content -LiteralPath $queueStatePath -Raw | ConvertFrom-Json
        }
    }
    catch { }
    return $null
}

function Write-GuardianState([string]$Status, [int]$Attempt, [string]$Detail = "") {
    $queueState = Read-QueueState
    [ordered]@{
        status = $Status
        recovery_attempt = $Attempt
        max_recovery_attempts = $MaxRecoveryAttempts
        bird_worker_count = $BirdWorkerCount
        spider_worker_count = $SpiderWorkerCount
        queue_status = if ($queueState) { [string]$queueState.status } else { "" }
        queue_stage = if ($queueState) { [string]$queueState.stage } else { "" }
        detail = $Detail
        updated_at = (Get-Date).ToString("o")
    } | ConvertTo-Json | Set-Content -LiteralPath $daemonStatePath -Encoding utf8
}

function Is-CredentialFailure([string]$Detail) {
    return $Detail -match "Invalid token|Unauthorized|forbidden|\b401\b|\b403\b"
}

try {
    $attempt = 0
    while ($true) {
        Write-GuardianState -Status "starting_queue" -Attempt $attempt
        try {
            & $queueRunner -QueueDirectory $QueueDirectory -BirdWorkerCount $BirdWorkerCount -SpiderWorkerCount $SpiderWorkerCount
            if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) {
                throw "Queue process exited with code $LASTEXITCODE."
            }
            $state = Read-QueueState
            if ($state -and [string]$state.status -eq "complete") {
                Write-GuardianState -Status "complete" -Attempt $attempt
                Write-Host "DeepSeek r2/r3 guardian completed the queue."
                break
            }
            throw "Queue returned without a complete state."
        }
        catch {
            $detail = $_.Exception.Message
            $queueState = Read-QueueState
            if ($queueState -and $queueState.detail) { $detail = "$detail | $($queueState.detail)" }
            if (Is-CredentialFailure -Detail $detail) {
                Write-GuardianState -Status "blocked_by_credentials" -Attempt $attempt -Detail $detail
                throw "Guardian stopped: provider credentials require manual renewal."
            }
            $attempt += 1
            if ($attempt -gt $MaxRecoveryAttempts) {
                Write-GuardianState -Status "paused_after_recovery_limit" -Attempt $attempt -Detail $detail
                throw "Guardian exhausted $MaxRecoveryAttempts bounded recovery attempts."
            }
            $delay = [Math]::Min(600, $InitialRecoveryDelaySeconds * $attempt)
            Write-GuardianState -Status "waiting_to_resume" -Attempt $attempt -Detail "$detail; retrying in $delay seconds."
            Write-Warning "Queue stopped: $detail. Resuming from saved records in $delay seconds (attempt $attempt/$MaxRecoveryAttempts)."
            Start-Sleep -Seconds $delay
        }
    }
}
finally {
    if ($mutex) {
        $mutex.ReleaseMutex()
        $mutex.Dispose()
    }
}
