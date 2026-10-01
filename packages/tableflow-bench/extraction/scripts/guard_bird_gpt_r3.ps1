param(
    [string]$ResultDirectory = "",
    [string]$RunLabel = "bird_zcloud_gpt_terra_fair_r3_h90_verified_20260929",
    [ValidateRange(1, 8)]
    [int]$WorkerCount = 4,
    [ValidateRange(1, 50)]
    [int]$BatchSize = 15,
    [ValidateRange(15, 300)]
    [int]$CheckIntervalSeconds = 60,
    [ValidateRange(60, 1800)]
    [int]$RestartCooldownSeconds = 180,
    [ValidateRange(1, 20)]
    [int]$MaxRestarts = 8
)

$ErrorActionPreference = "Stop"

if (-not $ResultDirectory) {
    $repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..\..\..")).Path
    $ResultDirectory = Join-Path $repoRoot "packages\tableflow-bench\extraction\results\$RunLabel"
}

$runner = Join-Path $PSScriptRoot "run_bird_gpt_parallel_resumable.ps1"
$queueStatePath = Join-Path $ResultDirectory "parallel_queue_state.json"
$guardStatePath = Join-Path $ResultDirectory "guard_state.json"
$logPath = Join-Path $ResultDirectory "guard.log"
New-Item -ItemType Directory -Force -Path $ResultDirectory | Out-Null

$createdNew = $false
$mutex = [System.Threading.Mutex]::new($false, "DataFlowTableBirdGptR3Guard", [ref]$createdNew)
if (-not $createdNew) {
    throw "A BIRD GPT r3 guard is already running."
}

function Write-GuardLog([string]$Message) {
    $line = "$(Get-Date -Format o) $Message"
    Add-Content -LiteralPath $logPath -Value $line -Encoding utf8
    Write-Host $line
}

function Get-QueueStatus {
    if (-not (Test-Path -LiteralPath $queueStatePath)) { return "missing" }
    try { return ((Get-Content -LiteralPath $queueStatePath -Raw | ConvertFrom-Json).status) }
    catch { return "unreadable" }
}

function Get-LiveWorkerCount {
    return @(
        Get-CimInstance Win32_Process | Where-Object {
            $_.Name -in @("powershell.exe", "pwsh.exe") -and
            $_.CommandLine -match "run_bird_deepseek_fair_formal\.ps1" -and
            $_.CommandLine -match [regex]::Escape($RunLabel)
        }
    ).Count
}

function Get-LiveSupervisorCount {
    return @(
        Get-CimInstance Win32_Process | Where-Object {
            $_.Name -in @("powershell.exe", "pwsh.exe") -and
            $_.CommandLine -match "run_bird_gpt_parallel_resumable\.ps1" -and
            $_.CommandLine -match [regex]::Escape($ResultDirectory)
        }
    ).Count
}

function Get-HealthyServiceCount {
    $healthy = 0
    foreach ($port in 6000, 6100, 6200, 6300) {
        try {
            $response = Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$port/health" -TimeoutSec 3
            if ($response.StatusCode -eq 200) { $healthy++ }
        }
        catch { }
    }
    return $healthy
}

$restartCount = 0
$lastRestartAt = [datetime]::MinValue
if (Test-Path -LiteralPath $guardStatePath) {
    try {
        $prior = Get-Content -LiteralPath $guardStatePath -Raw | ConvertFrom-Json
        $restartCount = [int]$prior.restart_count
        if ($prior.last_restart_at) { $lastRestartAt = [datetime]::Parse($prior.last_restart_at) }
    }
    catch { Write-GuardLog "Ignoring unreadable prior guard state." }
}

try {
    Write-GuardLog "Guard started for $RunLabel."
    while ($true) {
        $queueStatus = Get-QueueStatus
        if ($queueStatus -eq "complete") {
            Write-GuardLog "Run is complete; guard exiting."
            break
        }

        $workers = Get-LiveWorkerCount
        $supervisors = Get-LiveSupervisorCount
        $healthyServices = Get-HealthyServiceCount
        $now = Get-Date
        $restartAllowed = (($now - $lastRestartAt).TotalSeconds -ge $RestartCooldownSeconds)

        $state = [ordered]@{
            updated_at = $now.ToString("o")
            queue_status = $queueStatus
            live_workers = $workers
            live_supervisors = $supervisors
            healthy_services = $healthyServices
            restart_count = $restartCount
            last_restart_at = if ($lastRestartAt -eq [datetime]::MinValue) { $null } else { $lastRestartAt.ToString("o") }
        }
        $state | ConvertTo-Json | Set-Content -LiteralPath $guardStatePath -Encoding utf8

        if ($workers -eq 0 -and $supervisors -eq 0 -and $restartAllowed) {
            if ($restartCount -ge $MaxRestarts) {
                Write-GuardLog "Restart limit reached ($MaxRestarts); guard remains alive without launching more workers."
            }
            else {
                $args = @(
                    "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $runner,
                    "-StartAt", "1", "-EndAt", "300",
                    "-WorkerCount", "$WorkerCount", "-BatchSize", "$BatchSize",
                    "-ResultDirectory", $ResultDirectory, "-RunLabel", $RunLabel
                )
                $process = Start-Process -FilePath "powershell.exe" -ArgumentList $args -WindowStyle Hidden -PassThru
                $restartCount++
                $lastRestartAt = $now
                Write-GuardLog "No live workers or supervisor (queue=$queueStatus, services=$healthyServices/4); started bounded resume PID=$($process.Id), restart $restartCount/$MaxRestarts."
            }
        }

        Start-Sleep -Seconds $CheckIntervalSeconds
    }
}
finally {
    if ($createdNew) { $mutex.ReleaseMutex() | Out-Null }
    $mutex.Dispose()
}
