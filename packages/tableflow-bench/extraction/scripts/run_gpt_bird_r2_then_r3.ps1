param(
    [ValidateRange(1, 8)]
    [int]$WorkerCount = 4,
    [ValidateRange(1, 50)]
    [int]$BatchSize = 15,
    [ValidateRange(1, 3)]
    [int]$MaxStageAttempts = 2,
    [string]$R2ResultDirectory = "packages/tableflow-bench/extraction/results/bird_zcloud_gpt_terra_fair_r2_h90_verified_20260929",
    [string]$R3ResultDirectory = "packages/tableflow-bench/extraction/results/bird_zcloud_gpt_terra_fair_r3_h90_verified_20260929",
    [string]$QueueDirectory = "packages/tableflow-bench/extraction/results/gpt_bird_r2_r3_verified_queue_20260929"
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$queueRoot = if ([IO.Path]::IsPathRooted($QueueDirectory)) { $QueueDirectory } else { Join-Path $projectRoot $QueueDirectory }
$statePath = Join-Path $queueRoot "queue_state.json"
$runner = Join-Path $PSScriptRoot "run_bird_gpt_parallel_resumable.ps1"
New-Item -ItemType Directory -Force -Path $queueRoot | Out-Null

function Resolve-FromProject([string]$Path) {
    if ([IO.Path]::IsPathRooted($Path)) { return $Path }
    return (Join-Path $projectRoot $Path)
}

function Save-State([string]$Stage, [string]$Status, [string]$Detail) {
    [ordered]@{
        updated_at = (Get-Date).ToString("o")
        stage = $Stage
        status = $Status
        detail = $Detail
        worker_count = $WorkerCount
        batch_size = $BatchSize
        model = "gpt-5.6-terra"
        cli_agent_mode = "action-json"
        request_timeout_seconds = 90
    } | ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding utf8
}

function Test-GatewayStop([string]$Message) {
    return $Message -match "(?i)invalid token|quota|insufficient|balance|credit|authentication"
}

function Get-ActiveStageTaskCount([string]$ResultDirectory) {
    $marker = [regex]::Escape((Resolve-FromProject $ResultDirectory))
    return @(Get-CimInstance Win32_Process | Where-Object {
        $_.Name -eq "python.exe" -and $_.CommandLine -match $marker -and $_.CommandLine -match "bird_interact\.cli run"
    }).Count
}

function Test-StageComplete([string]$ResultDirectory) {
    $stateFile = Join-Path (Resolve-FromProject $ResultDirectory) "parallel_queue_state.json"
    if (-not (Test-Path -LiteralPath $stateFile)) { return $false }
    try {
        return ((Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json).status -eq "complete")
    }
    catch { return $false }
}

function Wait-ForActiveR2Tasks {
    while ((Get-ActiveStageTaskCount $R2ResultDirectory) -gt 0) {
        Save-State -Stage "bird-r2" -Status "waiting_for_existing_r2" -Detail "Existing GPT r2 task processes are still writing results."
        Start-Sleep -Seconds 60
    }
}

function Invoke-Stage([string]$Stage, [string]$ResultDirectory) {
    for ($attempt = 1; $attempt -le $MaxStageAttempts; $attempt++) {
        if (Test-StageComplete $ResultDirectory) { return }
        Save-State -Stage $Stage -Status "running" -Detail "attempt $attempt/$MaxStageAttempts"
        try {
            & $runner -StartAt 1 -EndAt 300 -WorkerCount $WorkerCount -BatchSize $BatchSize `
                -ResultDirectory $ResultDirectory -RunLabel ([IO.Path]::GetFileName((Resolve-FromProject $ResultDirectory)))
            if (-not (Test-StageComplete $ResultDirectory)) {
                throw "$Stage returned without a complete parallel queue state."
            }
            return
        }
        catch {
            if (Test-GatewayStop $_.Exception.Message) {
                Save-State -Stage $Stage -Status "paused_gateway" -Detail $_.Exception.Message
                throw
            }
            Save-State -Stage $Stage -Status "recovering" -Detail $_.Exception.Message
            if ($attempt -eq $MaxStageAttempts) { throw }
            Start-Sleep -Seconds (30 * $attempt)
        }
    }
}

try {
    Wait-ForActiveR2Tasks
    Invoke-Stage -Stage "bird-r2" -ResultDirectory $R2ResultDirectory
    Save-State -Stage "bird-r2" -Status "complete" -Detail "r2 complete; starting independent r3."
    Invoke-Stage -Stage "bird-r3" -ResultDirectory $R3ResultDirectory
    Save-State -Stage "complete" -Status "complete" -Detail "GPT BIRD r2 and r3 completed."
}
catch {
    if (-not (Test-GatewayStop $_.Exception.Message)) {
        Save-State -Stage "failed" -Status "failed" -Detail $_.Exception.Message
    }
    throw
}
