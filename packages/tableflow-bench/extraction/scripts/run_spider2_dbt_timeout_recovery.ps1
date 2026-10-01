param(
    [Parameter(Mandatory = $true)][string]$ResultDirectory,
    [string]$ManifestName = "retry_manifest.json",
    [string]$Model = "deepseek-v4-flash",
    [ValidateRange(1, 100)][int]$MaxTurns = 20,
    [ValidateRange(600, 7200)][int]$ProcessWatchdogSeconds = 1800,
    [switch]$ValidateOnly
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "../../../..")).Path
$resultRoot = if ([IO.Path]::IsPathRooted($ResultDirectory)) {
    $ResultDirectory
} else {
    Join-Path $projectRoot $ResultDirectory
}
$manifestPath = Join-Path $resultRoot $ManifestName
$preflightPath = Join-Path $resultRoot "preflight.json"
if (-not (Test-Path -LiteralPath $manifestPath)) { throw "Missing retry manifest: $manifestPath" }
if (-not (Test-Path -LiteralPath $preflightPath)) { throw "Missing preflight report: $preflightPath" }

$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
$items = @($manifest.items)
if ($items.Count -eq 0) { throw "Retry manifest contains no items." }
foreach ($item in $items) {
    if ($item.backend -notin @("our", "claude-code", "codex") -or -not $item.task_id) {
        throw "Retry manifest contains an invalid backend-task item."
    }
}

foreach ($port in 4033, 4034, 4035) {
    try {
        $response = Invoke-RestMethod -Uri "http://127.0.0.1:$port/v1/models" -TimeoutSec 5
        if ($Model -notin @($response.data.id)) { throw "Model $Model is not exposed on port $port." }
    } catch {
        throw "Required localhost evaluation bridge on port $port is unavailable: $($_.Exception.Message)"
    }
}

$workerScript = Join-Path $PSScriptRoot "run_spider2_dbt_timeout_recovery_worker.ps1"
$logDirectory = Join-Path $resultRoot "logs"
$taskDirectory = Join-Path $resultRoot "retry-tasks"
New-Item -ItemType Directory -Force -Path $logDirectory | Out-Null
New-Item -ItemType Directory -Force -Path $taskDirectory | Out-Null
$jobs = @()
$validatedWorkers = @()
foreach ($backend in @("our", "claude-code", "codex")) {
    $taskIds = @($items | Where-Object { $_.backend -eq $backend } | ForEach-Object { [string]$_.task_id })
    if ($taskIds.Count -eq 0) { continue }
    $taskFile = Join-Path $taskDirectory "$backend.json"
    $taskIds | ConvertTo-Json | Set-Content -LiteralPath $taskFile -Encoding utf8

    $validationText = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $workerScript `
        -ResultDirectory $resultRoot `
        -Backend $backend `
        -TaskFile $taskFile `
        -Model $Model `
        -MaxTurns $MaxTurns `
        -ProcessWatchdogSeconds $ProcessWatchdogSeconds `
        -ValidateOnly
    if ($LASTEXITCODE -ne 0) { throw "Recovery worker validation failed for $backend." }
    $validation = $validationText | ConvertFrom-Json
    if (
        $validation.status -ne "validated" -or
        $validation.backend -ne $backend -or
        $validation.model -ne $Model -or
        [int]$validation.task_count -ne $taskIds.Count -or
        [int]$validation.max_turns -ne $MaxTurns -or
        [int]$validation.our_task_timeout_seconds -ne 0 -or
        [int]$validation.process_watchdog_seconds -ne $ProcessWatchdogSeconds
    ) {
        throw "Recovery worker validation returned mismatched configuration for $backend."
    }
    $validatedWorkers += $validation
}

@{
    status = "validated"
    validated_at_utc = (Get-Date).ToUniversalTime().ToString("o")
    manifest = $manifestPath
    workers = $validatedWorkers
} | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $resultRoot "recovery_validation.json") -Encoding utf8

if ($ValidateOnly) {
    $validatedWorkers | Format-Table backend, task_count, first_task, last_task, model, max_turns, process_watchdog_seconds -AutoSize
    exit 0
}

foreach ($validation in $validatedWorkers) {
    $backend = [string]$validation.backend
    $taskFile = [string]$validation.task_file
    $taskIds = @((Get-Content -LiteralPath $taskFile -Raw | ConvertFrom-Json) | ForEach-Object { [string]$_ })
    $process = Start-Process -FilePath "powershell.exe" -WindowStyle Hidden -PassThru -ArgumentList @(
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $workerScript,
        "-ResultDirectory", $resultRoot,
        "-Backend", $backend,
        "-TaskFile", $taskFile,
        "-Model", $Model,
        "-MaxTurns", $MaxTurns,
        "-ProcessWatchdogSeconds", $ProcessWatchdogSeconds
    ) -RedirectStandardOutput (Join-Path $logDirectory "$backend.stdout.log") `
      -RedirectStandardError (Join-Path $logDirectory "$backend.stderr.log")
    $jobs += [PSCustomObject]@{
        backend = $backend
        process_id = $process.Id
        task_count = [int]$validation.task_count
        first_task = $taskIds[0]
        last_task = $taskIds[-1]
    }
}

@{
    status = "running"
    started_at_utc = (Get-Date).ToUniversalTime().ToString("o")
    selection = "manifest_only"
    manifest = $manifestPath
    model_step_limit = $MaxTurns
    process_watchdog_seconds = $ProcessWatchdogSeconds
    jobs = $jobs
} | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $resultRoot "recovery_state.json") -Encoding utf8

$jobs | Format-Table -AutoSize
