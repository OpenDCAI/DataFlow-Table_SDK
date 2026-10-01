param(
    [int]$StartAt = 151,
    [int]$EndAt = 300,
    [ValidateRange(1, 8)]
    [int]$WorkerCount = 4,
    [ValidateRange(1, 50)]
    [int]$BatchSize = 15,
    [ValidateRange(1, 50)]
    [int]$MaxAttempts = 20,
    [int]$ProbeProcessId = 0,
    [string]$ResultDirectory = "packages/tableflow-bench/extraction/results/bird_zcloud_deepseek_v4_flash_fair_r1_20260914",
    [string]$RunLabel = "bird_zcloud_deepseek_v4_flash_fair_r1_20260914"
)

$ErrorActionPreference = "Stop"

$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$runner = Join-Path $PSScriptRoot "run_bird_deepseek_parallel_resumable.ps1"
$resultRoot = if ([IO.Path]::IsPathRooted($ResultDirectory)) {
    $ResultDirectory
}
else {
    Join-Path $projectRoot $ResultDirectory
}
$statePath = Join-Path $resultRoot "parallel_queue_state.json"
$manifestPath = Join-Path $projectRoot "packages/tableflow-bench/extraction/manifests/bird_interact_lite_exp_a300_seed20260823.json"
$blockingErrors = @("infra_failure", "cleanup_failure", "usage_unavailable", "quota_exhausted")
$targetTaskIds = @((Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json).task_ids)[($StartAt - 1)..($EndAt - 1)]

function Import-SavedGatewayEnvironment {
    foreach ($name in "BIRD_API_BASE", "BIRD_API_KEY") {
        $value = [Environment]::GetEnvironmentVariable($name, "User")
        if ($value) { Set-Item -Path "Env:$name" -Value $value }
    }
    if (-not $env:BIRD_API_BASE -or -not $env:BIRD_API_KEY) {
        throw "Saved BIRD gateway configuration is missing."
    }
}

function Test-DockerReady {
    & docker version --format "{{.Server.Version}}" 2>$null | Out-Null
    return $LASTEXITCODE -eq 0
}

function Test-GatewayReady {
    try {
        $base = $env:BIRD_API_BASE.TrimEnd("/")
        $response = Invoke-WebRequest -UseBasicParsing -Method Get -Uri "$base/models" `
            -Headers @{ Authorization = "Bearer $env:BIRD_API_KEY" } -TimeoutSec 30
        if ($response.StatusCode -ne 200) { return $false }
        $models = @(($response.Content | ConvertFrom-Json).data | ForEach-Object { $_.id })
        return $models.Count -eq 0 -or $models -contains "deepseek-v4-flash"
    }
    catch { return $false }
}

function Test-QueueComplete {
    if (-not (Test-Path -LiteralPath $statePath)) { return $false }
    try {
        $state = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
        if ($state.status -ne "complete" -or $state.start_at -ne $StartAt -or $state.end_at -ne $EndAt) {
            return $false
        }
        $incomplete = 0
        foreach ($backend in "our", "claude-code", "codex") {
            $output = Join-Path $resultRoot "a-interact/deepseek-v4-flash/replicate-01/$backend.jsonl"
            $completed = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::Ordinal)
            if (Test-Path -LiteralPath $output) {
                foreach ($line in [System.IO.File]::ReadLines($output)) {
                    if ([string]::IsNullOrWhiteSpace($line)) { continue }
                    $record = $line.TrimStart([char]0xFEFF) | ConvertFrom-Json
                    if ($blockingErrors -notcontains $record.error_class) {
                        [void]$completed.Add([string]$record.task_id)
                    }
                }
            }
            $incomplete += @($targetTaskIds | Where-Object { -not $completed.Contains([string]$_) }).Count
        }
        if ($incomplete -gt 0) {
            Write-Host "Queue traversal finished, but $incomplete backend-task result(s) still need an infrastructure retry."
            return $false
        }
        return $true
    }
    catch { return $false }
}

Import-SavedGatewayEnvironment

if ($ProbeProcessId -gt 0) {
    $probe = Get-Process -Id $ProbeProcessId -ErrorAction SilentlyContinue
    if ($probe) {
        Write-Host "Waiting for probe process $ProbeProcessId to finish."
        $probe.WaitForExit()
        Write-Host "Probe process $ProbeProcessId exited with code $($probe.ExitCode); preserved records will be reused."
    }
}

for ($attempt = 1; $attempt -le $MaxAttempts; $attempt++) {
    if (Test-QueueComplete) {
        Write-Host "BIRD supervised queue is complete through task $EndAt."
        exit 0
    }

    while (-not (Test-DockerReady)) {
        Write-Warning "Docker is unavailable; waiting 60 seconds without starting model calls."
        Start-Sleep -Seconds 60
    }
    while (-not (Test-GatewayReady)) {
        Write-Warning "The DeepSeek gateway is unavailable; waiting 60 seconds without starting evaluation workers."
        Start-Sleep -Seconds 60
        Import-SavedGatewayEnvironment
    }

    Write-Host "Starting supervised BIRD attempt $attempt/$MaxAttempts with $WorkerCount workers."
    try {
        $global:LASTEXITCODE = $null
        & $runner -StartAt $StartAt -EndAt $EndAt -BatchSize $BatchSize `
            -WorkerCount $WorkerCount -ResultDirectory $ResultDirectory `
            -RunLabel $RunLabel -SkipPreflight
    }
    catch {
        Write-Warning "BIRD attempt $attempt stopped: $($_.Exception.Message)"
    }

    if (Test-QueueComplete) {
        Write-Host "BIRD supervised queue is complete through task $EndAt."
        exit 0
    }
    if ($attempt -lt $MaxAttempts) {
        Write-Warning "Results were preserved; retrying the incomplete queue in 60 seconds."
        Start-Sleep -Seconds 60
    }
}

throw "BIRD supervised queue did not complete after $MaxAttempts attempts; inspect $statePath and worker logs."
