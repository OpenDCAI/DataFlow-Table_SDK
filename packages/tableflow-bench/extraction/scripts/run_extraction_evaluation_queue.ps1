param(
    [string]$PythonExecutable = "python",
    [string]$Model = "claude-sonnet-5",
    [int]$BatchSize = 15,
    [int]$BirdEndAt = 300,
    [int]$Spider2DbtEndAt = 67,
    [int]$MaxBatchAttempts = 3,
    [string]$BirdResultDirectory = "packages/tableflow-bench/extraction/results/bird_standard_services_ready_20260901",
    [string]$Spider2DbtResultDirectory = "packages/tableflow-bench/extraction/results/spider2_dbt_standard_services_ready_20260901",
    [string]$BirdAdkRoot = "D:\projects\Dataflow-Table\BIRD-Interact\BIRD-Interact-ADK",
    [switch]$SkipBird,
    [switch]$SkipSpider2Dbt
)

$ErrorActionPreference = "Stop"

if ($BatchSize -lt 1 -or $BirdEndAt -lt 1 -or $Spider2DbtEndAt -lt 1 -or $MaxBatchAttempts -lt 1) {
    throw "BatchSize, task limits, and MaxBatchAttempts must all be positive."
}

# Load persisted secrets into this fresh PowerShell process without printing them.
function Import-UserEnvironmentVariable {
    param([Parameter(Mandatory = $true)][string]$Name)

    # A queued child process can inherit stale gateway variables from the
    # desktop session. The per-user values are written by the initializer and
    # are the authoritative configuration for resumable evaluation runs.
    $value = [Environment]::GetEnvironmentVariable($Name, "User")
    if (-not [string]::IsNullOrWhiteSpace($value)) {
        Set-Item -Path "Env:$Name" -Value $value
    }
}

function Require-EnvironmentVariables {
    param([string[]]$Names)

    foreach ($name in $Names) {
        Import-UserEnvironmentVariable -Name $name
        if ([string]::IsNullOrWhiteSpace((Get-Item -Path "Env:$name" -ErrorAction SilentlyContinue).Value)) {
            throw "Required environment variable $name is not configured. Run the matching initialize_*_eval_environment.ps1 script once."
        }
    }
}

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultRoot = Join-Path $projectRoot "packages/tableflow-bench/extraction/results/evaluation_queue"
New-Item -ItemType Directory -Force -Path $resultRoot | Out-Null
$statePath = Join-Path $resultRoot "queue_state.json"
$logPath = Join-Path $resultRoot "queue_supervisor.log"

function Write-QueueLog {
    param([Parameter(Mandatory = $true)][string]$Message)

    $line = "$(Get-Date -Format o) $Message"
    Write-Host $line
    Add-Content -LiteralPath $logPath -Value $line -Encoding utf8
}

function Save-QueueState {
    param(
        [Parameter(Mandatory = $true)][string]$Phase,
        [int]$StartAt = 0,
        [int]$EndAt = 0,
        [string]$Status = "running",
        [string]$Message = ""
    )

    [ordered]@{
        updated_at_utc = (Get-Date).ToUniversalTime().ToString("o")
        phase = $Phase
        start_at = $StartAt
        end_at = $EndAt
        status = $Status
        message = $Message
        model = $Model
        bird_result_directory = $BirdResultDirectory
        spider2_dbt_result_directory = $Spider2DbtResultDirectory
    } | ConvertTo-Json | Set-Content -LiteralPath $statePath -Encoding utf8
}

function Test-HttpEndpoint {
    param([Parameter(Mandatory = $true)][string]$Uri)

    try {
        return (Invoke-WebRequest -UseBasicParsing -Uri $Uri -TimeoutSec 5).StatusCode -eq 200
    }
    catch {
        return $false
    }
}

function Ensure-DockerDesktop {
    try {
        & docker info *> $null
        if ($LASTEXITCODE -eq 0) { return }
    }
    catch {
        # Start Docker Desktop below.
    }

    $dockerDesktop = Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe"
    if (-not (Test-Path -LiteralPath $dockerDesktop)) {
        throw "Docker Desktop is not available at $dockerDesktop. Start or install Docker Desktop before resuming BIRD."
    }
    Write-QueueLog "Docker Desktop is unavailable; starting it before the BIRD batch."
    # docker desktop start waits for the engine when invoked synchronously.
    # Run it detached so the supervisor can enforce its own bounded readiness
    # timeout and later retry after a reboot or transient Desktop failure.
    Start-Process -FilePath "docker.exe" -ArgumentList @("desktop", "start") -WindowStyle Hidden
    for ($attempt = 1; $attempt -le 90; $attempt++) {
        Start-Sleep -Seconds 2
        & docker info *> $null
        if ($LASTEXITCODE -eq 0) { return }
    }
    throw "Docker Desktop did not become ready within three minutes."
}

function Convert-WindowsPathToWslPath {
    param([Parameter(Mandatory = $true)][string]$Path)

    $resolved = (Resolve-Path -LiteralPath $Path).Path
    if ($resolved -notmatch "^([A-Za-z]):\\(.*)$") {
        throw "Cannot convert non-drive path to WSL path: $resolved"
    }
    return "/mnt/$($matches[1].ToLower())/$($matches[2] -replace '\\', '/')"
}

function Ensure-BirdRuntime {
    $requiredHealth = @(
        "http://127.0.0.1:6000/health",
        "http://127.0.0.1:6001/health",
        "http://127.0.0.1:6002/health"
    )
    $servicesReady = @($requiredHealth | Where-Object { Test-HttpEndpoint -Uri $_ }).Count -eq $requiredHealth.Count
    if (-not $servicesReady) {
        Ensure-DockerDesktop
        if (-not (Test-Path -LiteralPath $BirdAdkRoot)) {
            throw "BIRD_ADK_ROOT is missing: $BirdAdkRoot"
        }
        # Docker Desktop restores its engine independently of the benchmark's
        # PostgreSQL container. Bring up the official isolated database before
        # asking WSL services to connect to port 5432.
        Push-Location $BirdAdkRoot
        try {
            & docker compose up -d postgresql
            if ($LASTEXITCODE -ne 0) {
                throw "docker compose could not start the BIRD postgresql service (exit $LASTEXITCODE)."
            }
            $databaseReady = $false
            for ($attempt = 1; $attempt -le 30; $attempt++) {
                & docker compose exec -T postgresql pg_isready -U root -d postgres *> $null
                if ($LASTEXITCODE -eq 0) {
                    $databaseReady = $true
                    break
                }
                Start-Sleep -Seconds 2
            }
            if (-not $databaseReady) {
                throw "The BIRD postgresql service did not become ready within one minute."
            }
        }
        finally {
            Pop-Location
        }
        $wslAdkRoot = Convert-WindowsPathToWslPath -Path $BirdAdkRoot
        $wslStartScript = Convert-WindowsPathToWslPath -Path (Join-Path $projectRoot "packages/tableflow-bench/extraction/scripts/start_bird_adk_services_wsl.sh")
        Write-QueueLog "Starting the official BIRD services in WSL."
        $wslCommand = "export BIRD_ADK_ROOT='$wslAdkRoot'; export BIRD_ADK_PYTHON='`$HOME/.venvs/bird-interact-adk/bin/python'; export BIRD_REPLACE_SERVICES=1; bash '$wslStartScript'"
        $wslOutput = @(& wsl -d Ubuntu-24.04 -- bash -lc $wslCommand 2>&1)
        $wslExitCode = $LASTEXITCODE
        foreach ($line in $wslOutput) {
            Write-QueueLog "BIRD WSL: $line"
        }
        if ($wslExitCode -ne 0) {
            throw "The BIRD WSL service startup command failed with exit code $wslExitCode."
        }
    }

    foreach ($endpoint in $requiredHealth) {
        if (-not (Test-HttpEndpoint -Uri $endpoint)) {
            throw "BIRD service is not healthy: $endpoint"
        }
    }

    if (-not (Test-HttpEndpoint -Uri "http://127.0.0.1:4011/v1/models")) {
        Write-QueueLog "Starting local BIRD protocol bridges."
        & (Join-Path $PSScriptRoot "start_bird_protocol_bridges.ps1")
        if ($LASTEXITCODE -ne 0) {
            throw "BIRD protocol bridge startup failed with exit code $LASTEXITCODE."
        }
    }
    if (-not (Test-HttpEndpoint -Uri "http://127.0.0.1:4011/v1/models")) {
        throw "Codex protocol bridge is not healthy at http://127.0.0.1:4011/v1/models."
    }
}

function Invoke-QueueBatch {
    param(
        [Parameter(Mandatory = $true)][string]$Phase,
        [Parameter(Mandatory = $true)][int]$StartAt,
        [Parameter(Mandatory = $true)][int]$EndAt,
        [Parameter(Mandatory = $true)][scriptblock]$Command
    )

    for ($attempt = 1; $attempt -le $MaxBatchAttempts; $attempt++) {
        Save-QueueState -Phase $Phase -StartAt $StartAt -EndAt $EndAt -Status "running" -Message "batch attempt $attempt/$MaxBatchAttempts"
        Write-QueueLog "[$Phase][$StartAt-$EndAt] starting batch attempt $attempt/$MaxBatchAttempts."
        try {
            & $Command
            Save-QueueState -Phase $Phase -StartAt $StartAt -EndAt $EndAt -Status "completed" -Message "batch completed"
            Write-QueueLog "[$Phase][$StartAt-$EndAt] completed."
            return
        }
        catch {
            $message = $_.Exception.Message
            Save-QueueState -Phase $Phase -StartAt $StartAt -EndAt $EndAt -Status "retrying" -Message $message
            Write-QueueLog "[$Phase][$StartAt-$EndAt] failed on attempt $($attempt): $message"
            if ($attempt -eq $MaxBatchAttempts) { throw }
            Start-Sleep -Seconds (30 * $attempt)
        }
    }
}

$mutex = [Threading.Mutex]::new($false, "Local\DataFlowTableExtractionEvaluationQueue")
if (-not $mutex.WaitOne(0)) {
    Write-Host "Another evaluation queue supervisor is already running; exiting without starting a duplicate."
    exit 0
}

try {
    if (-not $SkipBird) {
        Require-EnvironmentVariables -Names @("BIRD_API_BASE", "BIRD_API_KEY")
        Ensure-BirdRuntime
        for ($start = 1; $start -le $BirdEndAt; $start += $BatchSize) {
            $end = [Math]::Min($start + $BatchSize - 1, $BirdEndAt)
            Invoke-QueueBatch -Phase "bird" -StartAt $start -EndAt $end -Command {
                & (Join-Path $PSScriptRoot "run_bird_large_scale_resumable.ps1") `
                    -PythonExecutable $PythonExecutable `
                    -StartAt $start -EndAt $end `
                    -Replicates @(1) -Models @($Model) `
                    -Backends @("our", "claude-code", "codex") `
                    -ResultDirectory $BirdResultDirectory `
                    -RunLabel "bird_standard_services_ready_20260901" `
                    -MaxInfraRetries 3 -SkipPreflight
                # PowerShell scripts do not always assign LASTEXITCODE when
                # their last operation is a cmdlet rather than a native tool.
                # Treat only an explicit non-zero native exit as a failure.
                $runnerExitCode = $LASTEXITCODE
                if ($null -ne $runnerExitCode -and $runnerExitCode -ne 0) {
                    throw "BIRD runner exited with code $runnerExitCode."
                }
            }
        }
    }

    if (-not $SkipSpider2Dbt) {
        Require-EnvironmentVariables -Names @("SPIDER2_DBT_ROOT", "SPIDER2_DBT_EXECUTABLE", "SPIDER2_DBT_API_BASE", "SPIDER2_DBT_API_KEY")
        for ($start = 1; $start -le $Spider2DbtEndAt; $start += $BatchSize) {
            $end = [Math]::Min($start + $BatchSize - 1, $Spider2DbtEndAt)
            Invoke-QueueBatch -Phase "spider2_dbt" -StartAt $start -EndAt $end -Command {
                & (Join-Path $PSScriptRoot "run_spider2_dbt_resumable.ps1") `
                    -PythonExecutable $PythonExecutable `
                    -StartAt $start -EndAt $end `
                    -Replicates @(1) -Models @($Model) -Backends @("our") `
                    -OurAgentMode "project_actions" -OurMaxTurns 48 `
                    -ResultDirectory $Spider2DbtResultDirectory `
                    -RunLabel "spider2_dbt_standard_services_ready_20260901" `
                    -SkipPreflight
                $runnerExitCode = $LASTEXITCODE
                if ($null -ne $runnerExitCode -and $runnerExitCode -ne 0) {
                    throw "Spider2-DBT runner exited with code $runnerExitCode."
                }
            }
        }
    }

    Save-QueueState -Phase "complete" -Status "completed" -Message "All configured evaluation batches have completed."
    Write-QueueLog "All configured BIRD and Spider2-DBT batches have completed."
}
catch {
    Save-QueueState -Phase "blocked" -Status "failed" -Message $_.Exception.Message
    Write-QueueLog "Queue stopped after its retry budget: $($_.Exception.Message)"
    throw
}
finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
